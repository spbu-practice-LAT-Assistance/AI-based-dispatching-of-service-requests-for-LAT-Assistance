FROM ghcr.io/prefix-dev/pixi:latest

WORKDIR /app

# Copy Pixi manifest and lockfile
COPY pixi.toml pixi.lock ./

# Install dependencies into Pixi environment
RUN pixi install --locked

# Copy application source code
COPY . .

# Run application using Pixi environment
CMD ["pixi", "run", "dev"]
