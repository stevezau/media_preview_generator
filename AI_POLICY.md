# AI policy

Contributions made with AI coding agents are welcome. The bar is the same as for any change: you understand it, it's
tested, and it can't damage anyone's media library.

## Contributing with an AI tool

- Say which tool you used in the pull request, in one line.
- Read every line before you open the PR, and be ready to explain any of it. "The AI wrote it" is not an
  answer to a review question.
- Anything beyond a small fix needs an issue that a maintainer has agreed to first. Unrequested large PRs are
  closed, whoever or whatever wrote them.
- Run the tests that cover your change and include the result. Changes to code that writes previews, deletes
  files or reads paths from outside follow `.claude/rules/library-safety.md`, with no exceptions.
- Write issues and PR descriptions yourself, or edit what a tool drafted until it says what you mean in as few
  words as it takes. Long generated text gets closed.

## The agent setup in this repo

Your agent can use the maintainer's configuration. Start with `AGENTS.md`; `.claude/README.md` is the map.

## Bots on this repository

- A bot labels each new issue, links likely duplicates, and posts a short first reply: the code a bug most likely
  involves, a docs page that may help, or which details are missing. The reply is built from fixed sentences. The
  maintainer reads every issue.
- An issue that waited three weeks for details the bot asked for is closed. Comment on it and the maintainer will see it.
- Code-writing agents run only when the maintainer starts them. An issue alone never starts one.
- An agent never pushes to `dev` or `main` and never touches a real media server. The maintainer reviews every
  contribution, then merges it or tells an agent to merge it into `dev`. Without asking, the maintainer's own agent may
  merge only the maintainer's small changes to docs, new tests and the code that works out where intros and credits are,
  once every check passes and the AI review has nothing above a low finding.
