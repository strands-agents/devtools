# Artifacts on PRs and issues

GitHub artifacts are Markdown or HTML documents that live on a PR's **Artifacts** tab or on an
issue, outside the comment thread. Use one for evidence that is too big or too rich for a comment:
a repro report, a diagram, a visual diff, a code tour. Keep the review or comment self-contained
anyway (finding, evidence, fix) and link the artifact from it. Viewers only see the tab after they
enable the preview, so an artifact supports a comment and never replaces it.

**PR artifact** (`use_github` REST): `PUT /repos/{o}/{r}/pulls/{n}/artifacts/{name}` with body
`{"type": "generic" | "embedded_html", "body": <Markdown or HTML>, "commit_oid": <the SHA you
reviewed>}`. A PUT with the same name adds a new version, so reuse the name on re-review.
- The name may contain only letters, digits, spaces, `.`, `-` and `_`. Anything else returns 404.
- `generic` is Markdown: Mermaid, fenced code, images by URL.
- `embedded_html` is a self-contained page that can run scripts. Inline images as `data:` URIs:
  `use_github` can't reach the attachment upload host.
- The artifact URL is `https://github.com/{o}/{r}/pull/{n}/artifacts/{number}`, with `number` taken
  from the response.

**Issue artifact:** `POST /repos/{o}/{r}/issues/{n}/artifacts` with
`{"type": "generic" | "plan" | "link" | "embedded_html", "name", "body"}`. Update it by number
with `PATCH .../artifacts/{number}`.

Both need write access to the PR or issue. Without it, a write returns 404 (PR) or 403 (issue). In
that case, put the evidence in the comment itself:

| Need | Use |
|---|---|
| A concrete fix on a diff line | a `suggestion` block in the inline review comment |
| A flow, sequence or state | a `mermaid` fenced block of about 9 nodes or fewer |
| A full repro script or long output | a secret gist (`POST /gists`), with the deciding lines inline |
| An image | render it (`skills/diagrams`), commit it to an orphan `review-assets` branch of your own fork, and embed it by commit-pinned `raw.githubusercontent.com` URL |

Artifacts, gists and that branch can be read by anyone who can see the repo or has the link. Never
put secrets, credentials or private-repo content in a public one.
