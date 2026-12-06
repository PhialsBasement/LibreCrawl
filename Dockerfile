# Use Python 3.11 slim image as base
FROM python:3.11-slim

# Set working directory
WORKDIR /app

# Install system dependencies required for Playwright and Chrome
RUN apt-get update && apt-get install -y \
    wget \
    gnupg \
    ca-certificates \
    fonts-liberation \
    libasound2 \
    libatk-bridge2.0-0 \
    libatk1.0-0 \
    libatspi2.0-0 \
    libcups2 \
    libdbus-1-3 \
    libdrm2 \
    libgbm1 \
    libgtk-3-0 \
    libnspr4 \
    libnss3 \
    libwayland-client0 \
    libxcomposite1 \
    libxdamage1 \
    libxfixes3 \
    libxkbcommon0 \
    libxrandr2 \
    xdg-utils \
    gosu \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements first for better layer caching
COPY requirements.txt .

# Install Python dependencies
RUN pip install --no-cache-dir -r requirements.txt

# Install Playwright system dependencies for all browsers (requires root)
RUN playwright install-deps

# Create a non-root user to run the application
RUN groupadd -r librecrawl && useradd -r -g librecrawl -u 1000 librecrawl \
    && mkdir -p /home/librecrawl && chown -R librecrawl:librecrawl /home/librecrawl

# Copy application code
COPY --chown=librecrawl:librecrawl . .

# Create directory for user database if it doesn't exist
RUN mkdir -p /app/data && chown -R librecrawl:librecrawl /app/data

# Change ownership of the entire app directory
RUN chown -R librecrawl:librecrawl /app

# Switch to non-root user
USER librecrawl

# Install all Playwright browsers as non-root user (installs to /home/librecrawl/.cache/ms-playwright)
RUN playwright install

# Switch back to root so the entrypoint can fix ownership of a bind-mounted
# /app/data (e.g. created by the Docker daemon as root:root) before dropping
# privileges to librecrawl via gosu
USER root

# Install the entrypoint (strip CRLF in case of a Windows checkout)
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN sed -i 's/\r$//' /usr/local/bin/docker-entrypoint.sh \
    && chmod +x /usr/local/bin/docker-entrypoint.sh

# Expose Flask port
EXPOSE 5000

# Set environment variables
ENV FLASK_APP=main.py
ENV PYTHONUNBUFFERED=1
ENV PLAYWRIGHT_BROWSERS_PATH=/home/librecrawl/.cache/ms-playwright

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]

# Run the application
# The command is handled by docker-compose.yml
CMD ["python", "main.py"]
