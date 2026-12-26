# lucidfetch Claude Code plugin

This directory is the Claude Code plugin configuration for LucidFetch.
Install this repository into the Python environment used by Claude Code
before enabling the plugin:

```text
python -m pip install -e ".[all]"
```

The plugin starts `python -m lucidfetch.mcp`. Search API keys are optional;
the direct-link search fallback works without them.
