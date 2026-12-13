# Pixi 0.85.0, индекс образов для linux/amd64 и linux/arm64.
FROM ghcr.io/prefix-dev/pixi@sha256:ca499ee4b996de4b22d1a6a269d2093a310f9bd0a1806cc73ba1086ebc097ff6

WORKDIR /app

# Copy Pixi manifest and lockfile
COPY pixi.toml pixi.lock ./

# Install dependencies into Pixi environment
RUN pixi install --locked

# Copy application source code
COPY . .

# Apply schema migrations and optional synthetic bootstrap before starting the container.
CMD ["pixi", "run", "--locked", "start"]
