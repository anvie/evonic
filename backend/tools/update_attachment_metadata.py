"""Label an existing upload for later retrieval without changing the file."""


def execute(agent, args):
    from models.db import db

    if not agent or not agent.get('id') or not agent.get('session_id'):
        return {'error': 'An agent and active session are required.'}
    attachment_id = args.get('attachment_id')
    if type(attachment_id) is not int or not 0 < attachment_id < 2**63:
        return {'error': 'A positive integer attachment_id is required.'}
    labels = {}
    for field, maximum in (('name', 150), ('description', 500)):
        if field in args:
            value = args[field]
            if not isinstance(value, str) or not value.strip() or len(value) > maximum:
                return {'error': f'{field} must contain 1 to {maximum} characters.'}
            labels[field] = value.strip()
    if not labels:
        return {'error': 'Provide a name, description, or both.'}
    if not db.update_attachment_metadata(agent['id'], agent['session_id'], attachment_id, **labels):
        return {'error': 'Attachment not found in this chat.'}
    return {'attachment_id': attachment_id, 'updated': True, **labels}
