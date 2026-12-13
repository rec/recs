set windows-shell := ["cmd.exe", "/c"]

# Run the local tests. Use 0 to run Python tests in the main process.
test workers="auto":
    uv run --locked --no-editable python -m pytest -n {{workers}} test
