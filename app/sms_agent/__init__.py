"""Two-way SMS agent "Elliot" (Phase 3). Webhook: app/api/sms_inbound.py. See CLAUDE.md in this folder.

Plain code around one OpenAI chat agent: signature / keywords / quiet_hours / outbox / debounce / pipeline (E1),
agent / llm / context / tools / summary (E2). Keep this file import-free so every module loads on its own.
"""
