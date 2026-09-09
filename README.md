# Media Downloader Component Registry

Local setup:
```
python3.14 -m venv .venv
source .venv/bin/activate
pip install uv
uv sync
```

## Admin backend deployment

The admin backend is invoked over SSH: `ssh <host> /opt/cr/admin/entrypoint.sh`.
It bootstraps its own `.venv` on each run (`uv sync`, installing `uv` itself
if needed), so a `git pull` on the server is enough to keep it runnable.

It reads `DATABASE_URL` and `STORAGE_PATH` from the environment. To setup
a relatively safe environment variable injection, you may do as follows:

1. Create a wrapper that ignores whatever command SSH was asked to run and
   always loads the secrets and execs the admin backend:
   ```bash
   cat <<'EOF' > /usr/local/sbin/cr-admin-shell
   #!/bin/bash
   set -a
   source <secrets-file>
   set +a
   exec <repo-path>/admin/entrypoint.sh
   EOF
   chmod +x /usr/local/sbin/cr-admin-shell
   echo /usr/local/sbin/cr-admin-shell >> /etc/shells
   ```
2. Create a dedicated deploy user with that wrapper as its login shell —
   sshd invokes a user's shell as `<shell> -c <command>` for any
   `ssh host command`, so this is all it takes, no `sshd_config` changes:
   `useradd --system --create-home --shell /usr/local/sbin/cr-admin-shell <deploy-user>`
3. Store real secrets outside the repo, readable only by that user:
   ```
   DATABASE_URL=postgresql://...
   STORAGE_PATH=/var/lib/cr/storage
   ```
4. Point the CLI's server config at `<deploy-user>@<host>`.
