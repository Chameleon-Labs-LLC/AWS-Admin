# aws-admin usage

`aws-admin` is a command-line tool for two jobs:

1. **Amplify environment variables** — view, edit, and deploy the env vars of an
   AWS Amplify app *without the secret values ever being printed to your
   terminal* (where they could end up in shell history, logs, or an AI-chat
   transcript).
2. **Database admin** — run read-only (and carefully gated read-write) queries
   against your RDS PostgreSQL database, with results written to private files
   instead of your screen.

If you've never used it before, work through this page top to bottom.

## Prerequisites

Before anything else, you need:

- **Python 3.12 or newer** — check with `python3 --version`.
- **An AWS account** with at least one Amplify app (and optionally an RDS
  PostgreSQL instance for the `db` commands).
- **AWS credentials on this machine.** `aws-admin` uses the same credentials
  as the official AWS CLI (the files in `~/.aws/`). If you've never set those
  up:
  1. Install the AWS CLI: <https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html>
  2. Create an access key: AWS Console → click your account name (top right) →
     **Security credentials** → **Create access key**. (If your organization
     uses IAM Identity Center / SSO, use `aws configure sso` instead and ask
     your admin which profile to use.)
  3. Run `aws configure` and paste the key ID and secret when prompted. Set
     the default region to the one your apps live in (e.g. `us-east-1`).
  4. Verify: `aws sts get-caller-identity` should print your account ID, not
     an error.
- **A terminal text editor.** Several commands open your `$EDITOR` so that
  secret values go from your keyboard straight into an encrypted file, never
  through a command line. Check what yours is set to:

  ```bash
  echo $EDITOR
  ```

  If that prints nothing, pick one and add it to your shell profile, e.g.:

  ```bash
  echo 'export EDITOR=nano' >> ~/.bashrc && source ~/.bashrc
  ```

  (`nano` is the friendliest if you don't already know `vim`.)

## Install

From the repository root:

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

This creates a private Python environment in the `.venv` folder and
installs the `aws-admin` command into it. The command lives at
`.venv/bin/aws-admin`. To call it as just `aws-admin`, either activate
the environment first (`source .venv/bin/activate`) or use the full
path — the examples below assume it's on your PATH.

## First-time setup

Copy the example config and fill in your AWS values (the file is gitignored and
never leaves your machine):

```bash
mkdir -p ~/.config/aws-admin
cp config.example.toml ~/.config/aws-admin/config.toml
$EDITOR ~/.config/aws-admin/config.toml
```

`aws-admin` reads `account_id`, the `[database]` host/name, and one
`[apps.<Name>]` table per Amplify app from this file. Generic settings (region,
default branch, DB port/user/sslmode) have built-in defaults.

A filled-in config looks like this:

```toml
account_id = "123456789012"

[database]
host = "mydb.abc123xyz456.us-east-1.rds.amazonaws.com"
name = "myapp_production"

[apps.MyShop]
app_id = "d1a2b3c4d5e6f7"
aliases = ["shop", "ms"]
```

- The table name (`MyShop` above) is the app's display name — use the name
  shown in the Amplify console.
- `aliases` are short nicknames **you invent** so you can type
  `aws-admin env pull shop` instead of the full name. Any of the alias, the
  full name, or the raw app ID works on the command line.
- The reserved token `all` runs `pull`, `redeploy`, or `push` against every
  configured app in turn (each app's result prints as it completes; one app
  failing doesn't stop the rest). `all` is only accepted by those three
  commands — `diff` and `edit` work on a single app.
- Run any command with `-h` (e.g. `aws-admin env pull -h`, or just
  `aws-admin -h`) to see the list of configured apps and their aliases.

### Where to find the required values

You need three things: your **AWS account ID**, the **RDS endpoint + database
name**, and the **Amplify app ID** for each app you want to manage. There are
two ways to look them up — use whichever you're more comfortable with.

#### Option A: AWS Console (browser)

| Value | Where |
|-------|-------|
| `account_id` | Click your account name in the top-right corner of any console page — the 12-digit Account ID is shown in the dropdown (also on the [account page](https://console.aws.amazon.com/billing/home#/account)). |
| `[database] host` | [RDS console](https://console.aws.amazon.com/rds/home) → **Databases** → click your instance → **Connectivity & security** tab → **Endpoint** (looks like `name.xxxxxxxxxxxx.us-east-1.rds.amazonaws.com`). |
| `[database] name` | Same instance page → **Configuration** tab → **DB name**. If blank, it's whatever database your app created — check your app's `DATABASE_URL` (the path segment after the host/port). |
| `[apps.<Name>] app_id` | [Amplify console](https://console.aws.amazon.com/amplify/home) → click the app → **App settings** → **General settings** → **App ARN** ends in `apps/<app_id>` (a `d`-prefixed 14-character ID). It's also in the app's default domain: `https://<branch>.<app_id>.amplifyapp.com`. |

#### Option B: AWS CLI

These are all read-only calls using your default `~/.aws` profile (the same
auth `aws-admin` itself uses):

```bash
# account_id — 12-digit account ID
aws sts get-caller-identity --query Account --output text

# [apps] — every Amplify app's name and ID in one shot
aws amplify list-apps --query 'apps[].{name:name,appId:appId}' --output table

# [database] host and name — endpoint and DB name per RDS instance
aws rds describe-db-instances \
  --query 'DBInstances[].{endpoint:Endpoint.Address,dbname:DBName}' --output table
```

> **Do not** run `aws amplify get-app` / `get-branch` without a `--query` that
> excludes `environmentVariables` — the whole point of this tool is keeping
> those values out of your terminal and shell history. The `list-apps` query
> above is safe as written.

If `DBName` comes back empty (common when the database was created by the
application rather than at instance creation), get the name from your app's
`DATABASE_URL` — it's the path segment after the host and port.

### Verify it works

Pull one app's env vars into the local encrypted snapshot:

```bash
aws-admin env pull shop
```

You should see something like `MyShop: 26 app-level keys, 0 branch-level keys`
— counts only, never values. If you get an auth error, re-check the
**Prerequisites** section; if you get "unknown app", re-check the
`[apps.<Name>]` table and aliases in your config.

## Key concepts (30 seconds)

- **Snapshot** — an encrypted local copy of an app's env vars, stored in
  `~/.config/aws-admin/vaults/`. `pull` refreshes it from AWS; `edit` changes
  it locally; `push` sends it back to AWS. Amplify itself remains the source
  of truth.
- **Dry run** — `push` *without* `--apply` changes nothing; it only shows
  which keys would be added/removed/changed. This is the default on purpose:
  you always get to review before anything happens.
- **Key-only output** — every command prints key *names* only (e.g.
  `changed: STRIPE_SECRET_KEY`), never the values.

## Rotating a secret (e.g. a Stripe key)

1. `aws-admin env pull shop` — refresh the local snapshot from Amplify.
2. `aws-admin env edit shop` — your editor opens with `KEY=value` lines;
   change the value, save, and close the editor. The temp buffer is RAM-backed
   (`/dev/shm`) and shredded on close, so the plaintext never persists on disk.
3. `aws-admin env push shop` — dry run: review the key-only diff (should show
   `changed: <KEY>` and nothing you didn't intend).
4. `aws-admin env push shop --apply --redeploy` — actually apply the change and
   start a redeploy so the app picks it up. (Amplify apps only read env vars
   at build time, which is why the redeploy matters.)

### Rotating one shared secret across several apps

When the same secret (e.g. `AI_STREAM_SECRET`) is shared by multiple apps, use
`env rotate` to enter the new value **once** and apply it to every app's local
snapshot:

```
aws-admin env pull all                          # refresh local snapshots first
aws-admin env rotate AI_STREAM_SECRET cl hc qs  # or 'all' instead of a list
```

- `rotate` never calls AWS — it only edits your local snapshots, so pull first.
  If any listed app has no snapshot yet, it aborts and tells you which to pull.
- Your editor opens once (RAM-backed, shredded on close) for the new value; it
  is written to every level (app- and branch-level) where the key already
  exists.
- If an app doesn't have the key, you're asked whether to add it (at app-level).
- Each changed snapshot is backed up first, under
  `~/.config/aws-admin/backups/`.
- Output is key/app names only — the value is never shown.

Then push as usual, one app or all:

```
aws-admin env push cl --apply --redeploy
aws-admin env push all --apply --redeploy
```

## Copying keys from one app to another

To give a new app the same secret another app already has (an AI provider key,
say), copy it between the two encrypted snapshots. Nobody types, pastes or sees
the value: it moves from one snapshot to the other in memory.

```
aws-admin env pull cl                   # source: refresh its snapshot
aws-admin env pull st                   # destination: refresh its snapshot
aws-admin env copy ANTHROPIC_API_KEY OPENAI_API_KEY --from cl --to st
aws-admin env push st                   # dry run: key-only diff
aws-admin env push st --apply --redeploy
```

- `copy` never calls AWS. It changes only the destination's local snapshot, so
  pull both apps first; if either has no snapshot, it stops and names it.
- Every key must be in the source snapshot, or nothing is copied and the
  missing keys are named. A key set to different values at app- and
  branch-level in the source is refused too (fix that with `env edit` first);
  otherwise the branch-level value wins, as it does in Amplify.
- A key the destination doesn't have is added at app-level. A key it already
  has with the **same** value is reported as unchanged.
- A key the destination already has with a **different** value is never
  replaced silently: the copy is refused, nothing is written, and the keys are
  named. Re-run with `--overwrite` to replace them (at every level where the
  key lives in the destination).
- `--rename SRC=DST` stores a key under another name in the destination, e.g.
  `--rename OPENAI_API_KEY=AI_OPENAI_KEY`. Repeat it for several keys.
- `--from` and `--to` must be different apps; `all` is not accepted.
- The destination snapshot is backed up first, under
  `~/.config/aws-admin/backups/`. The source snapshot is never modified.
- Output is key/app names only: never a value, its length, or a hash of it.

## Branch-level overrides

Amplify lets you set env vars at two levels: app-wide, and per-branch
(per-deployed-branch overrides that win over the app-wide value). `pull`
captures both; `edit` shows branch-level vars under a
`# ===== BRANCH-LEVEL =====` divider; `push --apply` updates branch-level
whenever the snapshot or remote has any. Best practice: keep branch-level
empty unless you have a specific reason.

## Recovery (undo a push)

Before every `--apply`, the tool saves the *previous* remote state to
`~/.config/aws-admin/backups/<app>-<timestamp>.enc`. If a push broke
something, the fastest recovery is usually: fix the value with
`env edit` + `env push --apply --redeploy` again. The backups are encrypted
with the same key as the vaults (`~/.config/aws-admin/vault.key`) if you ever
need to inspect one.

## Database admin

The `db` commands talk to the PostgreSQL database from the `[database]`
section of your config. Connections always use TLS (`sslmode=require`) and
are **read-only unless you explicitly say otherwise**.

### One-time: store the password

```bash
aws-admin db set-password
```

You'll get a hidden prompt (nothing echoes while you type). The password is
stored encrypted in `~/.config/aws-admin/` — you only do this once, and never
type the password on a command line.

Then confirm connectivity:

```bash
aws-admin db check
```

### Curated queries

The tool ships with a small set of pre-written, read-only queries:

```bash
aws-admin db list                 # see what's available
aws-admin db run user-count --show
```

Results are written to a private file in `~/.config/aws-admin/results/` and
only a summary is printed. Add `--show` to print rows inline **only when the
result is not sensitive** (counts are fine; emails or tokens are not).

### Looking up a user by a sensitive value

Suppose you need to find a user by email without the email address landing in
your shell history:

1. Write a file `lookup.sql` with a `{{PLACEHOLDER}}` where the value goes:
   ```sql
   SELECT id, email, "emailVerified" FROM users WHERE email = {{EMAIL}};
   ```
2. `aws-admin db run ./lookup.sql` — your editor opens with an `EMAIL=` line;
   fill in `EMAIL=the@address`, save, close. The value is bound as a query
   parameter (it never appears in the SQL text, your shell history, or the
   database logs) and the temp buffer is shredded.
3. Read the saved result file (its path is printed); or add `--show` only if
   the result is non-sensitive.

### Making a change safely

Writes are double-gated so you can't change data by accident:

1. `aws-admin db run ./change.sql --write` — runs your statement in a
   transaction, prints the affected row count, then **rolls back**. Nothing is
   changed yet; this is a preview.
2. If the row count is what you expected:
   `aws-admin db run ./change.sql --write --commit` — same statement, but this
   time it's kept.

### Cleaning up result files

```bash
aws-admin db clean-results
```

deletes the saved CSVs in `~/.config/aws-admin/results/`.

## Test site (`aws-admin testsite`)

`testsite` builds a separate, disposable test copy of one Amplify SSR app: its
own Amplify app and its own database (plus a login role that owns it) on the
same RDS instance. Use it to prove a risky change (a framework major, an auth
change, a migration) on real Amplify before it reaches production.

Add a `[testsite]` table to `config.toml` (see `config.example.toml`). The tool
refuses names that overlap production: the production database, the admin DB
user, or any configured app.

```bash
gh auth token | aws-admin testsite up --github-token-stdin   # role + database + Amplify app (token only needed to create the app)
aws-admin testsite branch main      # connect a branch: basic auth on, auto-build off
aws-admin testsite deploy main      # build and wait; exits 4 unless the job SUCCEEDs
aws-admin testsite exec -- npx prisma db push --skip-generate   # any command, with the test DATABASE_URL in its env only
aws-admin testsite seed             # upsert an admin and a non-admin email/password test account
aws-admin testsite smoke main       # read-only HTTP checks; exits 4 if any check fails
aws-admin testsite status           # app, branches, last jobs, database, isolation check
aws-admin testsite creds --to-file ~/testsite-creds.txt   # 0600 file for a human (logins and the admin's test-only TOTP secret); prints the path only
aws-admin testsite down --yes       # delete the app, drop the database and role, remove local state
```

What keeps it isolated:

- **Separate app:** none of the source app's env vars exist on it. Its only
  app-level vars are `AUTH_SECRET`, `AUTH_TRUST_HOST`, `DATABASE_URL`,
  `MFA_ENCRYPTION_KEY` (a test-only key from the local vault; after `up` pushes
  it, redeploy any already-deployed branch with `testsite deploy <branch>`)
  and Cloudflare's public Turnstile test keys; each branch gets `AUTH_URL`,
  `NEXTAUTH_URL` and `SITE_URL` for its own URL.
- **Separate database:** `CONNECT` on it is revoked from `PUBLIC`. Every `up`
  and `status` checks that the role has no role memberships, and no privilege on
  any table, view, sequence or column and no schema `CREATE` in any other
  database that accepts connections and that the role can `CONNECT` to
  (templates included). This is an isolation check, not a full privilege
  audit: it does not look inside databases the role cannot connect to (grants
  there become usable if `CONNECT` is granted later), system schemas, function
  `EXECUTE` (granted to `PUBLIC` by default), large objects, or foreign
  servers. An existing role is
  only changed if it carries this tool's marker comment; a database is only
  adopted if that role owns it, and `down` only drops a database that carries
  the marker too.
- **No compute role:** the SSR runtime has no AWS credentials. `up` refuses to
  continue if one is attached.
- **Secrets:** generated locally, stored in the vault
  (`~/.config/aws-admin/testsite/secrets.enc`), never printed. The role password
  is sent to Postgres as a SCRAM-SHA-256 verifier, so plaintext never reaches
  the server or its logs.

If the app's migration history cannot build its schema from an empty database,
build it with `testsite exec -- npx prisma db push`, then mark each migration
applied with `testsite exec -- npx prisma migrate resolve --applied <name>`.
