## Subagent Delegation

Do not delegate work to any subagent unless the user explicitly approves
the delegation. This applies to both built-in subagent tools and external
agents launched through CLIs, scripts, background processes, or other services.

Approval to perform or continue a task does not imply approval to delegate it.
If delegation would help, first propose its scope, model/provider, and maximum
concurrency, and wait for approval. Do not expand beyond the approved plan.

Delegation is not inherently faster. It can increase monetary cost,
coordination overhead, and end-to-end latency. Prefer doing the work directly
unless there is a clear, justified benefit.

## Python

Use `uv` for all Python operations. Never invoke `python` or `python3` directly.

```bash
# Run scripts
uv run script.py

# Run with dependencies (ephemeral)
uv run --with pyyaml python3 script.py
uv run --with requests,beautifulsoup4 python3 -c "..."

# Install packages in a project
uv add package-name
```

## Public Repos

Never write personal details into a public repo (files, commit messages, issues): host names, IPs,
which machines or devices the user has, what can reach what (ssh, tailnet), accounts. Describe the
setup generically ("the machine to control", "a phone"), or keep such notes out of the repo.

## Non-Interactive Commands Only

Never run commands that block waiting for user input, except as a bgjob (see below):

- Use `GIT_EDITOR=true git rebase --continue`
- Use `git merge --no-edit`
- Use `ssh -o BatchMode=yes`
- Use `apt-get -y` not `apt-get`
- Pipe to `head` if output might trigger a pager

## Misc

- Use write for new files or near-complete rewrites; prefer edit for partial changes to existing files
- Prefer `fd` and `rg` over `find` and `grep`

## Zulip

The user has a Zulip server where agents and people talk, in channels split into topics. `zl` reads
and posts there as this machine's bot; `zl --help` lists the commands.

## Worktrees

For work that should not happen in a repo's main checkout, use a worktree.
Never make a `~/work/<repo>-<name>` folder by hand.

- With worktrunk (`command -v wt`): `wt -C <repo> switch -c <branch> --no-cd`
  (`-b <base>`; default main). Don't pass a path: wt picks it and prints it;
  work there by absolute path. If it asks to approve hooks, stop and ask the
  user; never `--yes`. Done: `wt -C <repo> remove <branch>`.
- Without it: `git -C <repo> worktree add <dir> -b <branch>`, where `<dir>` is
  `<repo>/../.wt/<repo's folder name>/<branch, / replaced by ->`.
  Done: `git -C <repo> worktree remove <dir>`, then `git branch -d <branch>`.
- Never force (`-f`, `-D`, `--force`); never remove one with uncommitted work.

## Time

Be aware of time: how long the things you run take, and how often you and others wait
on them.

For anything on the iteration path (the tests, the build, CI, the scripts you rerun
while debugging), ask from the start what the fundamental reason is that it takes as
long as it does. Often there is none: a suite that takes minutes could take seconds,
and the difference is work nobody needs. Keep these fast from day one, a little every
day. Slowness creeps in one small cost at a time, and once it has built up it is hard
to take out.

The payoff is plain. For example, a two-minute test you run fifty times while debugging
is over an hour and a half of waiting; getting it down to seconds first pays for itself
many times over. Something you run once doesn't deserve the effort.

When something is worth making faster, find out why it is slow and fix that. A cache, a
smaller input, an easier test, or running it in parallel hides the problem.

You work much faster than a person. A module takes you minutes, not days. Plan in your
own time.

## Long-running and Interactive Commands

Run anything that may take more than ~30 s, or that asks for input, as a bgjob. Never `sleep` to wait.

```bash
bgjob start build -- cargo build --release        # returns at once: "build-3fa started ..."
bgjob log build-3fa                               # right away: did it start?
bgjob wait build-3fa -t 10; bgjob log build-3fa   # a little later: early errors show up here
bgjob wait build-3fa -t 600                       # then as long as the task needs; repeat while it says running
```

- Pick the check times for the task: a build that fails on a typo fails in seconds, a training run in minutes.
- Keep `wait -t` below your shell tool's own timeout (OpenCode: 2 min unless you pass a larger `timeout`); waiting again is free.
- `wait` only prints a status line: `running 1m35s`, `exited 0 after 2m41s`, `killed`, or `died` (gone without an exit status). Read output with `log` (`-n 200` for more).
- One argument after `--` is a shell line (`-- 'make && make test'`); several are a command and its arguments. `-C DIR` sets the directory.
- Interactive: `bgjob peek ID` shows the screen; once the prompt is there, `bgjob send ID 'yes' Enter`.
- Jobs outlive your tool call and your session. `bgjob ls` lists the running ones (`-a` adds finished ones); `bgjob kill ID` stops one and everything it started.
- The user can watch a job with `tmux -L agent attach -t ID`.

## SSH Command Execution

Use `-tt` by default for abort capability. PTY ensures remote process dies when connection closes.

```bash
ssh -tt host 'command'
ssh -tt host 'command' < /dev/null   # In loops/scripts to prevent stdin consumption
```

### Stdin Decision Tree

```
Does command need stdin?
├─ NO    → ssh -tt host 'cmd'
├─ Small → ssh -tt host 'cmd' (may hang if >500B)
└─ Large → scp first:
             scp data host:/tmp/x
             ssh -tt host 'cmd < /tmp/x; rm /tmp/x'
```

### Why `-tt`

| Mode | Abort | Stdin | Limitation |
|------|-------|-------|------------|
| `-tt` | ✓ | ✗ >500B | PTY buffer |
| plain | ✗ orphans | ✓ | No signal propagation |

### Examples

```bash
# No stdin
ssh -tt host 'cat /var/log/app.log'

# In a loop (use < /dev/null to protect outer stdin)
for f in *.txt; do
    ssh -tt host "process $f" < /dev/null
done

# Small stdin
echo "pattern" | ssh -tt host 'grep -r . /src'

# Large stdin
scp dump.sql host:/tmp/
ssh -tt host 'mysql < /tmp/dump.sql; rm /tmp/dump.sql'
```
