"""Transfers: a run root's evidence zipped into one payload and delivered to
each configured destination (`config`, `payload`, `destinations`, the
destination kinds, `registry`), and the payload read on another machine
(`read`). Nothing is imported here, so `cli.run_config` can import
`transfer.config` without pulling in the reader, which imports `cli`."""
