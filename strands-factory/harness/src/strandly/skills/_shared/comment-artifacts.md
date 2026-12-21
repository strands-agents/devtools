# Artifacts in GitHub comments

Reviews, issue replies and bug reports can carry more than prose. Add an artifact only when it gets
the point across faster than a sentence would, one per point, and keep the comment TL;DR-first.

| Need | Use |
|---|---|
| A concrete fix on a diff line | a `suggestion` block in the inline review comment, holding only the replacement lines |
| Code that shows the bug or the API shape | a fenced block with a language tag |
| A flow, sequence or state the reader must hold to see the problem | a `mermaid` fenced block. GitHub renders it, and it stays diffable. Keep it to about 9 nodes |
| A screenshot, a chart, or a figure Mermaid can't draw | a PNG (or SVG), see below |
| A full repro script, logs, or output over ~50 lines | a secret gist: `use_github` REST `POST /gists`. Link it, and keep the lines that decide the finding inline |

**Images.** GitHub has no API for uploading a comment attachment, so host the image yourself:

1. Render it and look at it first (`skills/diagrams`).
2. Commit it to an orphan `review-assets` branch on your own fork of the target repo (fork it with
   REST `POST /repos/{o}/{r}/forks` if you have none), under `<repo>/<number>/<name>.png`.
   Never commit it to the PR's branch or to the target repo.
3. Embed it with a commit-pinned URL so later pushes can't change it:
   `![what it shows](https://raw.githubusercontent.com/<you>/<repo>/<sha>/<path>)`.

Gists and that branch are public to anyone who has the link. Never put secrets, credentials or
private-repo content in either. When the target repo is private, use inline artifacts only.
