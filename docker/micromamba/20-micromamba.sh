# micromamba for user environments — interactive shells only.
#
# Deliberately not in the image's ENV: supervisord's programs (studio-api,
# JupyterLab, opencode) and Pegasus's tools must keep seeing only
# /usr/bin/python3. micromamba has no base environment and no Python of its
# own, so nothing here shadows the system interpreter until a user runs
# `micromamba activate <env>` in their own terminal.
# No MAMBA_ROOT_PREFIX here: micromamba's own default (~/.local/share/mamba)
# is what every shell sees, interactive or not, so envs land in one place.
if command -v micromamba >/dev/null 2>&1 && ! declare -F micromamba >/dev/null; then
    eval "$(micromamba shell hook --shell bash)"
fi
