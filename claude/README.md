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

## Skills per repo

Globally installed skills are off by default and turned on in the repos that need them. This keeps the skill list, which is loaded into every session, short.

Global defaults in `~/.claude/settings.json`:

- `enabledPlugins`: set every optional plugin to `false`.
- `skillOverrides`: set personal and rarely used built-in skills to `"user-invocable-only"`. Claude doesn't see them, but `/name` still works.
- `syncClaudeAiSkills`: `false`, so skills from claude.ai (`pdf`, `docx`, ...) are not loaded.

To turn skills on in a repo, add only what it needs to `.claude/settings.local.json`:

```json
{
  "enabledPlugins": { "aws-core@anthropic-plugin-directory": true },
  "skillOverrides": { "prompt-engineer": "on" }
}
```

- Use `.claude/settings.local.json` for personal choices. It is gitignored, so new worktrees don't get it. Use a committed `.claude/settings.json` if worktrees or other people need the setting.
- Precedence: `settings.local.json`, then the repo's `settings.json`, then `~/.claude/settings.json`.
- `skillOverrides` doesn't affect plugin skills: a plugin is on or off as a whole, including its MCP servers.
- Keep repo-specific skills in the repo's `.agents/skills/`, with `.claude/skills` as a symlink to it.

After installing a plugin at user level, set it to `false` in `~/.claude/settings.json` and turn it on where it is needed. Start a new session and check with `/context` (`/skill-doctor` shows cost and usage per skill).

## MCP servers per folder

Add MCP servers with local scope in the folders that need them, not with user scope, which loads their tools in every folder. This matters most for servers that can act on real accounts, such as `alpaca`, which can place orders and close positions.

Run in the folder that needs the server:

```sh
claude mcp add -s local alpaca -e ALPACA_API_KEY=... -e ALPACA_SECRET_KEY=... -- uvx alpaca-mcp-server
```

- To limit a server that is already global, add it with `-s local` in each folder first, then run `claude mcp remove -s user <name>`.
- Local scope belongs to the folder path, so another checkout of the same repo needs its own entry.
- Local and user entries, including API keys, are stored in plain text in `~/.claude.json`. Never commit that file.
- Check with `claude mcp list` in the folder.
