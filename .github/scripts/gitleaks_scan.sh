#!/usr/bin/env bash
set -euo pipefail

repo_dir="${1:?repo directory required}"
gitleaks_bin="${2:?gitleaks binary path required}"
config_dir="${3:?trusted config directory required}"

cd "$repo_dir"
rm -rf .gitleaksignore
echo '* diff' > .git/info/attributes
exec "$gitleaks_bin" detect --verbose --redact --ignore-gitleaks-allow \
  --config "$config_dir/.gitleaks.toml" \
  --gitleaks-ignore-path "$config_dir"
