# Repository guidance

## Commits

- Write every commit message in English and follow Conventional Commits.
- Keep commits separated by responsibility; do not combine unrelated changes.
- Use a clear scope when it helps identify the affected area, for example
  `feat(bot): add camera snapshots` or `chore(config): adopt Dynaconf`.

## Python and dependencies

- Use `uv` for the Python environment, dependency management, lockfile updates,
  and running project commands.
- Declare runtime and development dependencies in `pyproject.toml` and commit
  the corresponding `uv.lock` changes. Do not add a parallel requirements file.
- Keep the project compatible with the Python version declared in
  `pyproject.toml`.

## Configuration, validation, and logging

- Use Dynaconf to load application configuration, including local `.env`
  values.
- Use Pydantic models to validate configuration and structured application
  data at boundaries.
- Use Loguru for application logging; do not add standard-library logging
  configuration for application code.
- Never commit real tokens, credentials, or local `.env` files. Keep safe
  placeholders in `.env.example`.

## Deployment

- Use Docker Compose as the canonical server deployment. Keep the image build,
  runtime environment, and documented operations aligned with `Dockerfile` and
  `compose.yaml`.
- Keep secrets in the local `.env` file, excluded from version control and the
  Docker build context.
