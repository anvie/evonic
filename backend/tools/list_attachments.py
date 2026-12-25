"""Find previously received files without depending on the model's chat history."""

import os


def execute(agent, args):
    from models.db import db

    if not agent or not agent.get('id') or not agent.get('session_id'):
        return {'error': 'An agent and active session are required.'}
    query = args.get('query', '')
    limit = args.get('limit', 10)
    offset = args.get('offset', 0)
    if not isinstance(query, str) or len(query) > 500:
        return {'error': 'query must be a string of at most 500 characters.'}
    if type(limit) is not int or not 1 <= limit <= 50:
        return {'error': 'limit must be an integer from 1 to 50.'}
    if type(offset) is not int or not 0 <= offset < 2**63:
        return {'error': 'offset must be a non-negative integer.'}

    rows = db.search_attachments(agent['id'], agent['session_id'], query.strip(), limit + 1, offset)
    page = rows[:limit]
    for row in page:
        row['available'] = os.path.isfile(row.pop('file_path'))
    return {'attachments': page, 'next_offset': offset + limit if len(rows) > limit else None}
