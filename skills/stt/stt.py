#!/usr/bin/env -S uv run --script
# /// script
# requires-python = "==3.12.*"
# dependencies = [
#   "fireredasr2s @ git+https://github.com/FireRedTeam/FireRedASR2S@4e7d9aaf4482a47cec1724807026b9b151926eb5",
#   "torch==2.10.0",
#   "torchaudio==2.10.0",
#   "transformers==5.27.1",
#   "accelerate==1.16.0",
#   "huggingface-hub==2.8.0",
#   "kaldi-native-fbank==1.22.3",  # missing from upstream deps
#   "soundfile==0.13.1",
#   "yt-dlp==2026.10.21",
# ]
#
# [tool.uv]
# # fireredasr2s pins transformers==5.1.0, but only uses it for the BERT in its
# # punctuation model, which runs the same on 5.27. Cohere Transcribe 2 needs >=5.27.
# override-dependencies = ["transformers==5.27.1"]
#
# [[tool.uv.index]]
# name = "pytorch-cu130"
# url = "https://download.pytorch.org/whl/cu130"
# explicit = true
#
# [tool.uv.sources]
# torch = { index = "pytorch-cu130" }
# torchaudio = { index = "pytorch-cu130" }
# ///
"""Speech to text, local GPU. Stateless: models live in the Hugging Face cache.

  stt.py INPUT [-m qwen|cohere|firered] [--lang CODE] [--context TEXT] [--verbatim] [--json] [-o PREFIX]

INPUT       audio/video file, or any URL yt-dlp understands (podcast page,
            direct mp3, YouTube, Bilibili...).
-m          qwen    (default) Qwen3-ASR 1.7B + Qwen3-ForcedAligner: Chinese,
                    Chinese-English, dialects, 30 languages
            cohere  Cohere Transcribe 2 (2B): best for English, 13 more languages
            firered FireRedASR2-AED + punc: the previous Chinese default
--lang      qwen or cohere: a language code (zh, en, yue, ja...). Detected by default
--context   qwen only: names and terms to expect, as free text
--verbatim  cohere only: keep fillers and repetitions (default: clean)
--json      also write PREFIX.json: every segment with the start of each of its characters
-o          output prefix (default: input name in cwd)

Writes PREFIX.txt ("[hh:mm:ss] line" per segment) and PREFIX.srt.
"""
import os
import sys

# A system CUDA on LD_LIBRARY_PATH shadows the pinned pip CUDA libs (cuBLASLt
# mismatch -> CUBLAS_STATUS_NOT_INITIALIZED). The loader reads it only at
# process start, so re-exec once without it, however we were launched.
if os.environ.pop("LD_LIBRARY_PATH", None) is not None:
    os.execv(sys.executable, [sys.executable, *sys.argv])

# Otherwise transformers fetches compiled kernels from the Hub on every load. That costs
# about 8 s and runs code the pins don't cover, and the plain PyTorch layers are as fast here.
os.environ.setdefault("USE_HUB_KERNELS", "NO")

import argparse
import json
import re
import subprocess
import tempfile
import time
from pathlib import Path

from huggingface_hub import snapshot_download

# Pinned model revisions (Hugging Face commit SHAs).
MODELS = {
    "aed": ("FireRedTeam/FireRedASR2-AED", "2304afed56eacfee6256dee5937ed22ffa0b64ec", None),
    "vad": ("FireRedTeam/FireRedVAD", "7990aaccc6b7aec1e527743bd30201f2c4a03b8c", None),
    "punc": ("FireRedTeam/FireRedPunc", "e448fd967f44182a1c323cc30f5d89f2400c28da",
             ["*.txt", "*.yaml", "*.tar", "out_dict", "chinese-lert-base/*.json",
              "chinese-lert-base/*.txt", "chinese-lert-base/*.bin"]),
    "qwen": ("Qwen/Qwen3-ASR-1.7B-hf", "bcd2b5b7f32b480ab5790554cfa8347f246a14f3", None),
    "aligner": ("Qwen/Qwen3-ForcedAligner-0.6B-hf", "c07281df297b9905d24a508279258cccf987a064", None),
    "cohere": ("CohereLabs/cohere-transcribe-2.0", "e7a14c47621a0b2f905fe22e42f601ac0e218201",
               ["config.json", "generation_config.json", "processor_config.json",
                "special_tokens_map.json", "tokenizer.json", "tokenizer_config.json",
                "chat_template.jinja", "model.safetensors", "alignment_tokenizer/*"]),
}
COHERE_LANGS = ["ar", "de", "el", "en", "es", "fr", "it", "ja", "ko", "nl", "pl", "pt", "vi", "zh"]


def model(key):
    repo, rev, pats = MODELS[key]
    return snapshot_download(repo, revision=rev, allow_patterns=pats)


def fetch(src, tmp):
    """Return a path to the source audio, downloading if it's a URL."""
    if "://" not in src:
        return Path(src), Path(src).stem
    subprocess.run([sys.executable, "-m", "yt_dlp", "-q", "--no-playlist",
                    "-f", "bestaudio/best", "-o", f"{tmp}/dl.%(ext)s", src], check=True)
    title = subprocess.run([sys.executable, "-m", "yt_dlp", "--no-playlist", "--print",
                            "%(title)s", src], capture_output=True, text=True).stdout.strip()
    stem = "".join(c if c.isalnum() or c in "-_." else "_" for c in title)[:80] or "audio"
    return next(Path(tmp).glob("dl.*")), stem


def to_wav(path, tmp):
    wav = f"{tmp}/in.wav"
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", str(path),
                    "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", wav], check=True)
    return wav


def firered(wav, lang=None, verbatim=False, context=None):
    """-> [(start_s, end_s, text, None)]. bf16 ASR + length-bucketed batches (~100x RT)."""
    import logging
    logging.disable(logging.INFO)
    import transformers
    transformers.logging.set_verbosity_error()
    from fireredasr2s import FireRedAsr2System, FireRedAsr2SystemConfig

    cfg = FireRedAsr2SystemConfig()
    cfg.vad_model_dir = f"{model('vad')}/VAD"
    cfg.asr_model_dir = model("aed")
    cfg.punc_model_dir = model("punc")
    cfg.enable_lid = False
    cfg.asr_config.use_half = True
    cfg.asr_config.beam_size = 3        # beam 1 is faster but mangles terms
    cfg.asr_batch_size = 10**9          # hand everything to the bucketing wrapper
    cfg.punc_batch_size = 32
    s = FireRedAsr2System(cfg)

    orig = s.asr.transcribe

    def bucketed(uttids, wavs, bs=8):   # sort by length: 133% -> 10% padding
        order = sorted(range(len(wavs)), key=lambda i: len(wavs[i][1]))
        out = {}
        for i in range(0, len(order), bs):
            idx = order[i:i + bs]
            for r in orig([uttids[j] for j in idx], [wavs[j] for j in idx]):
                out[r["uttid"]] = r
        return [out[u] for u in uttids if u in out]  # too-short segs are dropped

    s.asr.transcribe = bucketed
    r = s.process(wav)
    return [(x["start_ms"] / 1000, x["end_ms"] / 1000, x["text"], None) for x in r["sentences"]]


# --- shared by Qwen and Cohere: punctuation, timing, cues ----------------------

CJK = "\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af"
HAN = re.compile(f"[{CJK}]")
IS_CJK = re.compile(f"[{CJK}\u3000-\u303f\uff08\uff09]")  # also 《》「」（）
LOOP = re.compile(r"(.{1,8}?)\1{7,}")      # a unit repeated 8+ times: a decoding loop
FULL = {",": "，", "?": "？", "!": "！", ":": "：", ";": "；", ".": "。"}


def cjk_punct(text):
    """Half-width punctuation next to CJK text -> full-width ("的,我" -> "的，我"); "8.6" stays."""
    def sub(m):
        p, prev, nxt = m.group(2), m.group(1), m.group(3)
        if p == "." and nxt and not IS_CJK.match(nxt):
            return m.group(0)
        if IS_CJK.match(prev) or (nxt and IS_CJK.match(nxt) and not prev.isdigit()):
            return prev + FULL[p] + nxt
        return m.group(0)
    return re.sub(r"(.)([,?!:;.]) ?(.?)", sub, text)


def timed_chars(text, words):
    """Times for every character of `text`, from the timed words.

    The aligner leaves out words it has no label for (in Chinese, characters such as
    羊 鸭 稻), so the words are found in the text in order, and the characters between
    them share the time between their neighbours."""
    t = [None] * len(text)
    pos = 0
    for w, s, e in words:
        i = text.find(w, pos, pos + len(w) + 24)
        if i < 0:
            continue
        n = len(w)
        for k in range(n):
            t[i + k] = (s + (e - s) * k / n, s + (e - s) * (k + 1) / n)
        pos = i + n
    # spread each run of untimed characters evenly over the gap around it
    i = 0
    while i < len(t):
        if t[i] is not None:
            i += 1
            continue
        j = i
        while j < len(t) and t[j] is None:
            j += 1
        p = t[i - 1][1] if i > 0 else (t[j][0] if j < len(t) else None)
        q = t[j][0] if j < len(t) else p
        if p is None:
            for k in range(i, j):
                t[k] = (None, None)
        else:
            step = (q - p) / (j - i)
            for k in range(i, j):
                t[k] = (p + step * (k - i), p + step * (k - i + 1))
        i = j
    return t


def cues(text, times, start, end):
    """Split one chunk into subtitle cues: at sentence ends, at commas once a cue is
    long, and at pauses. A cue that runs too long breaks at its last comma, or (in Chinese
    text without punctuation, which the model sometimes writes) at its longest pause.
    -> [(start_s, end_s, text, start of each character)]"""
    cjk = bool(HAN.search(text))
    lo, mid, hi = (8, 24, 36) if cjk else (20, 55, 84)

    def gap(k):                           # pause between character k and k+1
        if k + 1 >= len(text) or times[k][1] is None or times[k + 1][0] is None:
            return 0.0
        return times[k + 1][0] - times[k][1]

    def can_break(k):                     # never inside an English word
        return cjk or k + 1 == len(text) or text[k + 1] == " " or text[k] == " "

    out, a, i = [], 0, 0
    while i < len(text):
        n, ch = i + 1 - a, text[i]
        cut = None
        if (i + 1 == len(text) or (ch in "。？！.?!" and n >= lo) or (ch in "，,；;：:" and n >= mid)
                or (gap(i) > 0.8 and can_break(i) and n >= lo)):
            cut = i
        elif n >= hi:
            window = range(a + lo - 1, i + 1)
            commas = [k for k in window if text[k] in "，,；;：:、"]
            if commas:
                cut = commas[-1]
            else:
                ok = [k for k in window if can_break(k)]
                cut = max(ok, key=gap) if ok else None
        if cut is not None:
            while a <= cut and text[a].isspace():
                a += 1
            piece = text[a:cut + 1].rstrip()
            if piece:
                s = times[a][0] if times[a][0] is not None else start
                e = times[cut][1] if times[cut][1] is not None else end
                chars = [s if t is None else t for t, _ in times[a:a + len(piece)]]
                out.append((s, max(e, s), piece, chars))
            a = i = cut + 1
        else:
            i += 1
    return out


# --- Qwen3-ASR ------------------------------------------------------------------

def split_quiet(audio, sr=16000, max_s=30.0, search_s=5.0, win_s=0.1):
    """Chunks of at most max_s seconds, each cut at the quietest 100 ms of its last
    search_s seconds. -> [(start_sample, chunk)]"""
    import numpy as np
    n, size, look, win = len(audio), int(max_s * sr), int(search_s * sr), int(win_s * sr)
    out, a = [], 0
    while a < n:
        if n - a <= size:
            out.append((a, audio[a:]))
            break
        lo = a + size - look
        seg = audio[lo:a + size] ** 2
        energy = np.convolve(seg, np.ones(win), "valid")
        cut = lo + int(energy.argmin()) + win // 2
        out.append((a, audio[a:cut]))
        a = cut
    return out


def parrots(text, context):
    """Whether the text repeats the context, all of it or a phrase, which the model does over music and silence."""
    from difflib import SequenceMatcher
    m = SequenceMatcher(None, text, context, autojunk=False).find_longest_match()
    return m.size >= 20 or 2 * m.size >= len(text) > 0


def join_stops(texts):
    """The model ends every chunk with a full stop, though speakers also pause mid-sentence. Where a
    chunk ends in one, let the punctuation model decide, from the words on both sides."""
    from fireredasr2s.fireredpunc.punc import FireRedPunc, FireRedPuncConfig
    MARKS = "，。？！、,.?!；：《》“”"

    def words(t):
        return "".join(c for c in t if c not in MARKS)

    at = [i for i in range(len(texts) - 1) if texts[i].endswith("。") and HAN.search(texts[i][-6:])
          and HAN.search(texts[i + 1][:12])]
    if not at:
        return texts
    punc = FireRedPunc.from_pretrained(model("punc"), FireRedPuncConfig())
    left = [words(texts[i])[-60:] for i in at]
    right = [words(texts[i + 1])[:40] for i in at]
    texts = list(texts)
    for k in range(0, len(at), 64):
        for i, a, b, r in zip(at[k:], left[k:k + 64], right[k:],
                              punc.process([a + b for a, b in zip(left[k:k + 64], right[k:])])):
            seen, mark = 0, ""
            for c in r["punc_text"].replace(" ", ""):
                if c in MARKS:
                    if seen == len(a.replace(" ", "")):
                        mark = c
                        break
                else:
                    seen += 1
                    if seen > len(a.replace(" ", "")):
                        break
            texts[i] = texts[i][:-1] + mark
    return texts


def qwen(wav, lang=None, verbatim=False, context=None, bs=16):
    """-> [(start_s, end_s, text, chars)]. Qwen3-ASR 1.7B on <=30 s chunks cut at quiet
    points, batched, then Qwen3-ForcedAligner for character/word times (~150x RT)."""
    import warnings
    warnings.filterwarnings("ignore")
    import soundfile as sf
    import torch
    import transformers
    from transformers import AutoModelForMultimodalLM, AutoModelForTokenClassification, AutoProcessor
    transformers.logging.set_verbosity_error()

    proc = AutoProcessor.from_pretrained(model("qwen"))
    asr = AutoModelForMultimodalLM.from_pretrained(model("qwen"), dtype=torch.bfloat16, device_map="cuda").eval()

    audio, sr = sf.read(wav, dtype="float32")
    chunks = split_quiet(audio, sr)

    @torch.inference_mode()
    def transcribe(batch, context=context, **gen):
        inp = proc.apply_transcription_request(
            batch, language=[lang] * len(batch) if lang else None,
            prompt=[context] * len(batch) if context else None).to(asr.device, asr.dtype)
        out = asr.generate(**inp, max_new_tokens=448, do_sample=False, **gen)
        return proc.decode(out[:, inp["input_ids"].shape[1]:], return_format="parsed")

    results = []
    for i in range(0, len(chunks), bs):
        results += transcribe([c for _, c in chunks[i:i + bs]])
    for i, r in enumerate(results):          # rare decoding loops: retry once with a penalty
        if LOOP.search(r["transcription"]):
            retry = transcribe([chunks[i][1]], repetition_penalty=1.2)[0]
            if not LOOP.search(retry["transcription"]):
                results[i] = retry

    if context:
        for i, r in enumerate(results):
            if parrots(r["transcription"], context):
                results[i] = transcribe([chunks[i][1]], context=None)[0]

    for r, t in zip(results, join_stops([r["transcription"].strip() for r in results])):
        r["transcription"] = t

    del asr                                  # free it before the aligner loads: ~2 GB less at peak
    torch.cuda.empty_cache()
    aproc = AutoProcessor.from_pretrained(model("aligner"))
    aligner = AutoModelForTokenClassification.from_pretrained(
        model("aligner"), dtype=torch.bfloat16, device_map="cuda").eval()

    # the aligner covers 11 languages, the others keep chunk-level times
    ALIGNABLE = {"Chinese", "English", "Cantonese", "French", "German", "Italian", "Japanese",
                 "Korean", "Portuguese", "Russian", "Spanish"}
    todo = [i for i, r in enumerate(results) if r["transcription"].strip()
            and (r["language"] or "Chinese").split(",")[0].strip() in ALIGNABLE]
    words = {}
    for k in range(0, len(todo), bs):
        idx = todo[k:k + bs]
        langs = [(results[i]["language"] or "Chinese").split(",")[0].strip() for i in idx]
        with torch.inference_mode():
            ainp, wl = aproc.prepare_forced_aligner_inputs(
                audio=[chunks[i][1] for i in idx], transcript=[results[i]["transcription"] for i in idx],
                language=langs)
            ainp = ainp.to(aligner.device, aligner.dtype)
            logits = aligner(**ainp).logits
            timed = aproc.decode_forced_alignment(logits, ainp["input_ids"], wl,
                                                  aligner.config.timestamp_token_id)
        for i, t in zip(idx, timed):
            words[i] = [(w["text"], w["start_time"], w["end_time"]) for w in t]

    segs = []
    for i, ((s0, c), r) in enumerate(zip(chunks, results)):
        text = LOOP.sub(lambda m: m.group(1) * 3, r["transcription"]).strip()
        text = re.sub(f"(?<=[{CJK}]) +| +(?=[{CJK}])", "", text)  # "的 GPU 相关" -> "的GPU相关"
        if not text:
            continue
        off, dur = s0 / sr, len(c) / sr
        ws = [(w, off + s, off + e) for w, s, e in words.get(i, [])]
        text = cjk_punct(text)
        segs += cues(text, timed_chars(text, ws), off, off + dur)
    return segs


# --- Cohere Transcribe 2 -------------------------------------------------------

def cohere(wav, lang=None, verbatim=False, context=None, bs=16):
    """-> [(start_s, end_s, text, chars)]. Chunks of <=30 s split at quiet points, batched,
    word timestamps from the model's own 10 ms head (~300x RT)."""
    import warnings
    warnings.filterwarnings("ignore")
    import soundfile as sf
    import torch
    import transformers
    from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor
    transformers.logging.set_verbosity_error()

    path = model("cohere")
    proc = AutoProcessor.from_pretrained(path)
    asr = AutoModelForSpeechSeq2Seq.from_pretrained(path, dtype=torch.bfloat16, device_map="cuda").eval()
    mode = "verbatim" if verbatim else "clean"

    audio, sr = sf.read(wav, dtype="float32")
    fe = proc.feature_extractor
    keep = fe.max_audio_clip_s           # the processor re-splits anything over max - overlap
    fe.max_audio_clip_s = keep - fe.overlap_chunk_second
    chunks = [c.numpy() for c in fe._split_audio_chunks_energy(torch.from_numpy(audio))]
    fe.max_audio_clip_s = keep
    starts = [0]
    for c in chunks[:-1]:
        starts.append(starts[-1] + len(c))

    @torch.inference_mode()
    def run(batch, **gen):
        inp = proc.apply_transcription_request(batch, language=lang, transcript_mode=mode)
        inp = inp.to(asr.device, dtype=asr.dtype)
        out = asr.generate(**inp, return_alignment_logits=True, **gen)
        texts = proc.decode(out.sequences, skip_special_tokens=True)
        al = proc.align_word_timestamps(texts, out.alignment_logits, inp["attention_mask"], language=lang)
        return [(t, [(w["text"], *w["timestamp"]) for w in a["chunks"]]) for t, a in zip(texts, al)]

    results = []
    for i in range(0, len(chunks), bs):
        results += run(chunks[i:i + bs])
    for i, (text, _) in enumerate(results):  # rare decoding loops: retry once with a penalty
        if LOOP.search(text):
            retry = run([chunks[i]], repetition_penalty=1.2)[0]
            if not LOOP.search(retry[0]):
                results[i] = retry

    segs = []
    for (text, words), s0, c in zip(results, starts, chunks):
        text = LOOP.sub(lambda m: m.group(1) * 3, text).strip()
        if not text:
            continue
        off, dur = s0 / sr, len(c) / sr
        words = [(w, off + s, off + e) for w, s, e in words]
        text = cjk_punct(text)
        segs += cues(text, timed_chars(text, words), off, off + dur)
    return segs


def ts(sec, srt=False):
    ms = round(sec * 1000)
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}" if srt else f"{h:02}:{m:02}:{s:02}"


ENGINES = {"firered": firered, "qwen": qwen, "cohere": cohere}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("input")
    ap.add_argument("-m", "--model", choices=list(ENGINES), default="qwen")
    ap.add_argument("--lang")
    ap.add_argument("--verbatim", action="store_true")
    ap.add_argument("--context")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("-o", "--out")
    a = ap.parse_args()
    if a.lang and a.model == "firered":
        ap.error("--lang is for -m qwen or -m cohere")
    if a.lang and a.model == "cohere" and a.lang not in COHERE_LANGS:
        ap.error(f"-m cohere --lang: one of {' '.join(COHERE_LANGS)}")
    if a.verbatim and a.model != "cohere":
        ap.error("--verbatim is for -m cohere")
    if a.context and a.model != "qwen":
        ap.error("--context is for -m qwen")

    with tempfile.TemporaryDirectory() as tmp:
        src, stem = fetch(a.input, tmp)
        wav = to_wav(src, tmp)
        t0 = time.time()
        segs = ENGINES[a.model](wav, lang=a.lang, verbatim=a.verbatim, context=a.context)
        el = time.time() - t0
    if not segs:
        sys.exit("stt: no speech recognized (see errors above)")

    prefix = Path(a.out or stem)
    prefix.with_suffix(".txt").write_text(
        "".join(f"[{ts(s)}] {t}\n" for s, _, t, _ in segs))
    prefix.with_suffix(".srt").write_text(
        "".join(f"{i}\n{ts(s, 1)} --> {ts(e, 1)}\n{t}\n\n"
                for i, (s, e, t, _) in enumerate(segs, 1)))
    if a.json:
        prefix.with_suffix(".json").write_text(json.dumps({
            "model": dict(zip(("repo", "revision"), MODELS["aed" if a.model == "firered" else a.model])),
            "lang": a.lang, "context": a.context,
            "segments": [{"start": round(s, 3), "end": round(e, 3), "text": t,
                          "chars": c and [round(x, 3) for x in c]} for s, e, t, c in segs],
        }, ensure_ascii=False))
    dur = segs[-1][1] if segs else 0
    print(f"{prefix}.txt  {prefix}.srt  ({len(segs)} segs, {dur / 60:.0f} min audio "
          f"in {el:.0f}s)", file=sys.stderr)


if __name__ == "__main__":
    main()
