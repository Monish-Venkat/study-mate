"""Turn a follow-up into a question the index can actually match.

A grounded tutor retrieves before it answers, so a conversation breaks at the
retrieval step, not the model: "Why does that happen?" shares no words with any
passage about refraction, nothing is retrieved, and the pipeline correctly
refuses for want of evidence. Putting the dialogue in the prompt does not help,
because by then there is nothing to ground against.

So a dependent follow-up is rewritten into a standalone query first, using the
conversation to resolve what "that" refers to. Self-contained questions skip
the rewrite entirely and cost nothing: on a CPU-bound local model an extra call
is seconds, and most questions do not need one.
"""
import re
from app.core.config import settings
from app.services.llm_client import generate_text, GenerationUnavailable

# Words that point at something said earlier rather than naming it.
REFERENTIAL = {
    'that', 'this', 'these', 'those', 'it', 'its', 'they', 'them', 'their',
    'he', 'she', 'his', 'her', 'above', 'again', 'previous', 'earlier',
    'former', 'latter', 'one', 'ones', 'same', 'there',
}
# Openers that cannot begin a standalone question, only continue one. "Why"
# and "how" are deliberately absent: "Why does a prism split white light?"
# stands perfectly well on its own, while the genuinely dependent "Why?" is
# already caught by length and "Why does that happen?" by its pronoun. The
# same goes for "explain" — "Explain the principle of superposition" needs no
# conversation, and "explain it again" is caught by "it".
CONTINUATIONS = ('and', 'but', 'so ', 'then', 'what about', 'also', 'ok', 'okay')
SHORT = 8
MAX_QUERY = 200
WORD = re.compile(r"[a-z']+")


def is_dependent(question: str) -> bool:
    """Would this question be meaningless on its own?"""
    words = WORD.findall(question.lower())
    if not words:
        return False
    if len(words) < SHORT:
        return True
    if REFERENTIAL & set(words):
        return True
    lowered = question.strip().lower()
    return any(lowered.startswith(opener) for opener in CONTINUATIONS)


def clean(raw: str) -> str:
    """Take a usable one-line query out of whatever the model returned."""
    text = (raw or '').strip()
    # Models like to label their own output and wrap it in quotes.
    text = re.sub(r'^(standalone\s+query|query|question|answer)\s*[:\-]\s*', '', text, flags=re.I)
    text = text.split('\n')[0].strip().strip('"\'`').strip()
    if len(text) > MAX_QUERY:
        text = text[:MAX_QUERY].rsplit(' ', 1)[0]
    return text


# Words a rewrite can share with the conversation without being about it.
STOPWORDS = {
    'what', 'why', 'how', 'when', 'where', 'which', 'who', 'does', 'did', 'do',
    'is', 'are', 'was', 'were', 'the', 'a', 'an', 'and', 'or', 'of', 'in', 'on',
    'for', 'to', 'from', 'with', 'that', 'this', 'it', 'its', 'explain', 'give',
    'tell', 'show', 'about', 'student', 'question', 'simple', 'example', 'again',
    'happen', 'happens', 'occur', 'occurs', 'me', 'my', 'you', 'your', 'can',
}


def _content(text: str) -> set:
    return {w for w in WORD.findall((text or '').lower()) if len(w) > 3 and w not in STOPWORDS}


def _on_topic(rewritten: str, conversation: str) -> bool:
    """Does the rewrite still name what the conversation was about?

    A rewrite is free to reword, but not to change the subject. One drifted
    from a thread about refraction to wave superposition, and because it read
    as a sensible query nothing downstream could tell: passages were retrieved,
    they graded as relevant, and the student got a confident answer to a
    question they had not asked. Sharing no content word with the conversation
    is the signal that it wandered, and the fallback is reliable in that case.
    """
    topic = _content(conversation)
    return not topic or bool(_content(rewritten) & topic)


def _last_question(history) -> str:
    for turn in reversed(history or []):
        if turn.get('role') == 'user':
            return turn.get('message', '')
    return ''


def _last_answer(history) -> str:
    for turn in reversed(history or []):
        if turn.get('role') == 'assistant':
            return turn.get('message', '')
    return ''


def fallback(question: str, history) -> str:
    """No model needed: the previous question carries the missing nouns.

    Used when there is nothing to rewrite with, or the rewrite comes back
    unusable. Searching both questions together is worse than a clean rewrite
    and far better than searching "why does that happen" alone.
    """
    previous = _last_question(history)
    return f'{previous} {question}'.strip() if previous else question


async def standalone_query(question: str, history) -> str:
    """The query to retrieve with, given what has already been said."""
    if not history or not is_dependent(question):
        return question
    previous = _last_question(history)
    if not previous:
        return question
    recent = history[-4:]
    transcript = '\n'.join(
        f"{'Student' if t.get('role') == 'user' else 'Tutor'}: {(t.get('message') or '')[:300]}"
        for t in recent)
    prompt = (
        'Rewrite the student\'s latest message as a standalone search query for a textbook index.\n'
        'Resolve every pronoun using the conversation, so the query names its subject.\n'
        'Keep it under 20 words. Reply with the query only: no quotes, no label, no explanation.\n\n'
        f'CONVERSATION:\n{transcript}\n\n'
        f'LATEST MESSAGE: {question}\n\nSTANDALONE QUERY:')
    try:
        rewritten = clean(await generate_text(
            settings.LLM_SMALL_MODEL, prompt, token_budget=60,
            system='You rewrite follow-up questions into standalone search queries. Output only the query.'))
    except (GenerationUnavailable, ValueError):
        return fallback(question, history)
    # A rewrite that lost the question, or answered it instead of rewriting it,
    # is worse than the honest fallback.
    if len(rewritten) < 3 or len(WORD.findall(rewritten.lower())) < 2:
        return fallback(question, history)
    # ...and so is one that changed the subject.
    if not _on_topic(rewritten, f'{previous} {_last_answer(history)}'):
        return fallback(question, history)
    return rewritten
