# Pixi 0.85.0, индекс образов для linux/amd64 и linux/arm64.
FROM ghcr.io/prefix-dev/pixi@sha256:ca499ee4b996de4b22d1a6a269d2093a310f9bd0a1806cc73ba1086ebc097ff6

# Apply Ubuntu security fixes missing from the pinned Pixi base.
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --only-upgrade --no-install-recommends \
       libc6 libc-bin login passwd \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Copy Pixi manifest and lockfile
COPY pixi.toml pixi.lock ./

# Install dependencies into Pixi environment
RUN pixi install --locked

# Copy application source code
COPY . .

# Run application using Pixi environment
# Run migrations, seed contractors/prices, and start application
CMD ["sh", "-ec", "pixi run --locked alembic upgrade head && pixi run --locked python seed_contractors.py && exec pixi run --locked start"]
