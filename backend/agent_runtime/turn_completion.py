"""Turn-scoped checks for promised work and delivery of original-photo banners."""
import re

_PROMISE = re.compile(
    r"(?:mohon|harap|tolong) tunggu|tunggu sebentar|sedang (?:saya )?(?:proses|diproses|kerjakan)"
    r"|\bsaya (?:akan |segera )(?:buat|susun|proses|lanjut|kerja|kirim|cek|perbaiki)"
    r"|\bplease wait\b|\bi(?:'ll| will) (?:now )?(?:start|continue|process|send|create|generate|work on)\b", re.I)
_BLOCKED = re.compile(r"\b(?:tidak bisa|belum bisa|terkendala|gagal|tidak dapat|cannot|can't|unable to|blocked)\b", re.I)
_ATTACHMENT = re.compile(r'\[Attached:[^\]]*?image/[^\]]*?\bid=(\d+)\b', re.I)
_BANNER = re.compile(r'\b(?:banner|poster|flyer)\b', re.I)
_ORIGINAL = re.compile(r'(?:pakai|gunakan|pasang|sertakan|use|keep|preserve)\s+(?:the |original )?(?:foto|photo|image)'
                       r'|foto asli|jangan (?:di)?(?:r)?ubah|unchanged', re.I)


def _text(message):
    content = message.get('content')
    if isinstance(content, list):
        return '\n'.join(str(p.get('text', '')) for p in content if isinstance(p, dict))
    return content if isinstance(content, str) else ''


class TurnCompletion:
    def __init__(self, messages):
        users = [_text(m) for m in messages if m.get('role') == 'user'][-6:]
        latest = users[-1] if users else ''
        self.indonesian = bool(re.search(r'\b(foto|buatkan|tolong|gunakan|revisi)\b', latest, re.I))
        self.planning = bool(re.search(
            r'\b(?:rencana|plan|how to|cara|contoh prompt|translate|terjemahkan|batalkan|cancel)\b', latest, re.I))
        choice = re.search(r'\b(?:foto )?(pertama|kedua|first|second)\b', latest, re.I)
        request = next((u for u in reversed(users[-4:]) if _BANNER.search(u)), '')
        creative = re.search(r'\b(?:referensi|reference|inspired|stylize|inspirasi)\b', latest, re.I)
        self.banner = bool(request and not self.planning and not creative and
                           (_ORIGINAL.search(latest) or (choice and _ORIGINAL.search(request))))
        self.greeting = bool(re.search(r'\bselamat\b', request, re.I))
        sender = re.search(r'\bdari\s+([A-Z]{2,})\b', request)
        self.sender = sender.group(1) if sender else None
        # Prefer an attachment on the request/reply itself. Never assume the
        # most recent of several separate photo messages is the intended one.
        ids = _ATTACHMENT.findall(latest)
        if not ids:
            for user in reversed(users[:-1]):
                found = _ATTACHMENT.findall(user)
                if not found and ids:
                    break
                ids[:0] = found
        self.ids = list(dict.fromkeys(ids))
        quoted = re.search(r'\[Replying to[^\]]*filename: "([^"]+)"', latest)
        if quoted:
            matches = [num for u in users for line in u.splitlines() if quoted[1] in line
                       for num in _ATTACHMENT.findall(line)]
            if len(matches) == 1:
                self.ids = matches
        if choice and len(self.ids) > 1:
            self.ids = [self.ids[int(choice[1].lower() in ('kedua', 'second'))]]
        self.artifact = None
        self.sent = False
        self.retried = False
        self.incomplete = False
        self.monitor = None
        self.jobs = set()

    def block(self, name, args):
        if not self.banner:
            return
        if name == 'generate_image':
            if len(self.ids) > 1:
                return 'Several photos are possible. Ask the user which photo to use.'
            if not args.get('original_attachment_id') or (
                    self.ids and str(args['original_attachment_id']) not in self.ids):
                return ('Preserve the requested photo. Use original_attachment_id, prompt for '
                        'the exact greeting and organization for the sender. Ask if unclear.')
            if self.greeting and 'selamat' not in str(args.get('prompt', '')).lower():
                return 'Include the requested greeting in the printed headline.'
            if self.sender and self.sender not in str(args.get('organization', '')).upper():
                return f'Include {self.sender} in the organization line.'
        if name == 'send_file':
            if self.sent:
                return 'Banner already sent. Do not resend.'
            if not self.artifact or args.get('file_path') != self.artifact:
                return ('Only send the verified local banner from generate_image with '
                        'original_attachment_id, headline and organization via /_self/artifacts/.')

    def observe(self, name, args, result):
        if not isinstance(result, dict) or 'error' in result or result.get('status') == 'error':
            return
        if name == 'bash' and isinstance(result.get('background_job'), dict):
            job_id = result['background_job'].get('job_id')
            if isinstance(job_id, str):
                self.jobs.add(job_id)
        if name == 'monitor' and result.get('monitor_id'):
            self.monitor = result['monitor_id']
        if not self.banner:
            return
        if (name == 'generate_image' and result.get('provider') == 'local-layout'
                and result.get('original_attachment_id') and result.get('headline')
                and result.get('organization') and result.get('artifacts')):
            self.artifact = '/_self/artifacts/' + result['artifacts'][0]['filename']
        if (name == 'send_file' and self.artifact and args.get('file_path') == self.artifact
                and result.get('result') == 'File sent successfully'):
            self.sent = True

    def _watched(self, agent_id, session_id):
        if not self.monitor or not self.jobs:
            return False
        from backend.agent_runtime.background_jobs import background_jobs
        from backend.agent_runtime.monitors import monitored_targets
        running = {j.job_id for j in background_jobs.running_for_session(session_id)}
        return any(m['monitor_id'] == self.monitor and m['job_id'] in self.jobs & running
                   for m in monitored_targets(agent_id, session_id))

    def check(self, content, agent_id, session_id):
        """Return a private correction or a truthful terminal fallback."""
        if self.sent or not content or self.planning:
            return
        promise = _PROMISE.search(content)
        if not self.banner and (not promise or content.rstrip().endswith('?')):
            return
        if not self.banner and re.search(r'\b(?:if you|jika|kalau|once you|after you)\b', content, re.I):
            return
        if not promise and ('?' in content or _BLOCKED.search(content)):
            self.incomplete = True
            return
        if self._watched(agent_id, session_id):
            self.incomplete = True
            return
        if not self.retried:
            self.retried = True
            hint = 'Perform the promised action now with tools. Report any blocker honestly.'
            if self.banner:
                hint = ('Use image-generator generate_image with original_attachment_id, literal '
                        'greeting in prompt and organization. Then send_file using /_self/artifacts/<filename>. '
                        'If multiple photos are ambiguous, ask which one. Report blockers honestly.')
                if self.artifact:
                    hint = f'Send the verified banner with send_file({self.artifact}) or report the failure.'
            return ('retry', hint)
        self.incomplete = True
        if self.banner:
            if len(self.ids) > 1:
                return ('stop', 'Foto mana yang ingin digunakan untuk banner?' if self.indonesian
                        else 'Which photo should I use for the banner?')
            if self.artifact:
                return ('stop', 'Banner sudah dibuat, tetapi pengiriman belum terkonfirmasi.' if self.indonesian
                        else 'The banner was created, but delivery is unconfirmed.')
            return ('stop', 'Banner dengan foto asli belum berhasil dibuat atau dikirim.' if self.indonesian
                    else 'I could not create or send the banner with the original photo.')
        return ('stop', 'Pekerjaan belum selesai. Tidak ada proses lanjutan yang terkonfirmasi.'
                if self.indonesian or re.search('tunggu|saya|diproses', content, re.I)
                else 'Work is incomplete. I could not confirm a follow-up job.')
