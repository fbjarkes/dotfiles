# Claude Code

## Third-party plugins

Do not use `autoUpdate` for third-party plugins: an update can run new, unreviewed code.

After adding a third-party marketplace:

1. Run `/plugin`, open **Marketplaces**, select it and check that auto-update is off.
2. Or check them all at once. No third-party marketplace should show `true` (`null` means the default: off for third-party, on for official):

   ```sh
   jq 'map_values(.autoUpdate)' ~/.claude/plugins/known_marketplaces.json
   ```

3. To update, review the changes first, change the pinned `ref` if there is one, then run `claude plugin marketplace update <marketplace>` and `claude plugin update <plugin>@<marketplace>`.

To enforce this, pin the marketplace to a reviewed commit in `settings.json`. Neither auto-updates nor manual updates move it until you change the SHA:

```json
"extraKnownMarketplaces": {
  "<marketplace>": {
    "source": {
      "source": "github",
      "repo": "<owner>/<repo>",
      "ref": "<full 40-character commit SHA>"
    }
  }
}
```
