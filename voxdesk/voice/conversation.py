from collections import deque

from . import TurnError


LANGUAGES = {'en': 'English', 'hi': 'Hindi', 'kn': 'Kannada'}


class Conversation:
    def __init__(self):
        self.history = deque(maxlen=3)

    def messages(self, text: str, language: str):
        if language not in LANGUAGES:
            raise TurnError(f'No spoken route configured for {language!r}; pin VOXDESK_LANGUAGE to an available voice if detection was wrong.')
        prompt = (
            f'You are the receptionist at a small clinic. Reply in {LANGUAGES[language]} using plain spoken language. '
            'Use one or two short sentences, with at most one follow-up question. Use details already supplied. '
            'You can discuss appointment preferences, but have no calendar, availability, pricing, or clinic knowledge. '
            'Never claim to have booked, changed or cancelled anything. Do not invent facts or give medical advice. '
            'Do not ask for sensitive identifiers. No markdown or hidden reasoning. /no_think'
        )
        messages = [{'role': 'system', 'content': prompt}]
        for user, assistant in self.history:
            messages += [{'role': 'user', 'content': user}, {'role': 'assistant', 'content': assistant}]
        return messages + [{'role': 'user', 'content': text[:600]}]

    def delivered(self, text: str, reply: str):
        self.history.append((text[:600], reply[:360]))