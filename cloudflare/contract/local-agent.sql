-- Synthetic record to check the MCP found-agent response in local CI.
INSERT OR IGNORE INTO agents (
    id, protocol_version, name, description, author, well_known_uri, url, version,
    capabilities, default_input_modes, default_output_modes, skills
) VALUES (
    '7f3ae170-56f2-4cf2-a497-6e5cbbf72501', '0.3.0', 'Example agent',
    'Synthetic contract fixture', 'Example author', 'https://fixture.example/.well-known/agent-card.json',
    'https://fixture.example/rpc', '1.0.0', '{}', '["text/plain"]', '["text/plain"]', '[]'
);
