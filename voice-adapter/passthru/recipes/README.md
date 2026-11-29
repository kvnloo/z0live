# passthru recipes

One file per meeting service. z0's meeting leg (`../meeting_leg.mjs`) loads every `*.mjs` here, plus any
in `$Z0LIVE_PASSTHRU_RECIPES` (colon-separated dirs, e.g. your own outside the repo), and uses the first
whose `match` fits the link. `generic.mjs` is the fallback and always goes last.

Recipes drive each service's **own, unmodified web app**: no forks, no servers of ours. Audio, video and
screen share are handled once for every service by `../inject.js`, so a recipe is only the clicks:

```js
export default {
  name: 'my-app',
  match: /my-app\.example\.com\//,       // which links this recipe handles
  home: 'https://my-app.example.com/',      // needed with create()
  rewrite: url => url,                      // optional: e.g. force the web client
  async create(page, cfg) { return link },  // optional: start a new meeting, return its share link
  async join(page, cfg) {},                 // fill cfg.name, press join
  async share(page) {},                     // optional: press the app's own share button
  async unshare(page) {},                   // optional
  async leave(page) {},                     // optional
};
```

When an upstream app moves a button, the fix is a few lines here. Prefer `getByRole`/`getByLabel` over CSS.

## Google Meet

Meet opens an unsigned browser session and introduces itself as `z0`. Set
`Z0LIVE_PASSTHRU_NAME` to change the guest name. In rooms that require admission, the leg
clicks **Ask to join** and waits for an in-call control before marking the leg joined.
`Z0LIVE_MEET_ADMIT_TIMEOUT_SECONDS` sets that wait (default `180`, range `1`–`900`).
The host must allow unsigned guests and, where required, allow knocking and admit `z0`.
A refusal does not trigger an account fallback.

Signed-in Meet is opt-in: set `Z0LIVE_MEET_SIGNED_IN=1` and point
`Z0LIVE_PASSTHRU_STATE` at a private Playwright storage-state file for the intended account.
That account's Google display name and avatar will be visible. Never commit a storage-state file.
