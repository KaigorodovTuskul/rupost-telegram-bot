# Development instructions

- Never read, print, copy, hash, upload or otherwise inspect working `.env` files,
  private credentials, mail databases or production mail. `.env.example` is a
  synthetic public template and can be read.
- Never dump process environment variables. Work with variable names and synthetic
  values only. Do not run the application against the real mailbox during development.
- Run tests with `uv run --no-env-file pytest`. Tests use synthetic credentials and
  forbid external network access and working dotenv reads inside the test process.
- Runtime dotenv loading is explicit through `uv run --env-file PATH`; application
  modules must not discover dotenv files or connect to services on import.
- Log safe event categories, never raw server errors, tokens, mail contents or config dumps.
- Keep the application single-user, single-process and lightweight. SQLite owns
  durable delivery state; blocking IMAP calls belong to one dedicated worker thread.
- Run `uv run --no-env-file ruff check .`, `uv run --no-env-file ruff format --check .`
  and the tests after functional changes. All package artifacts must exclude live data.

These instructions are behavioral rules, not OS-enforced isolation. The current
development environment has not been hardened to deny access to production secrets.
