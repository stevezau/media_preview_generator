# AI policy

Media Preview Generator is built with AI coding agents, and contributions made with them are welcome. The bar is
the same as for any change: you understand it, it's tested, and it can't damage anyone's media library.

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

The repo carries the configuration its maintainer's agents use, so yours can use it too. Start with `AGENTS.md`;
`.claude/README.md` is the map.

## Bots on this repository

- A bot reads each new issue. It labels it, links likely duplicates, and posts a short first reply: the code a bug
  most likely involves, a docs page that may help, or which details are missing. Its AI has no tools and writes
  none of the reply: it picks from lists, and the reply is built from fixed sentences. The maintainer reads every
  issue.
- An issue that waited three weeks for details the bot asked for is closed. Comment on it and the maintainer will see it.
- Code-writing agents run only when the maintainer starts them. An issue alone never starts one.
- An agent never merges, never pushes to `dev` or `main`, and never touches a real media server. A person reviews
  and merges every change.
