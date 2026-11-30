import json
import os
import sys
import time
import unicodedata


def peak_mib():
    if sys.platform == 'win32':
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [('size', wintypes.DWORD), ('faults', wintypes.DWORD), ('peak', ctypes.c_size_t),
                        ('remaining', ctypes.c_size_t * 7)]

        counters = Counters()
        counters.size = ctypes.sizeof(counters)
        if not ctypes.windll.psapi.GetProcessMemoryInfo(wintypes.HANDLE(-1), ctypes.byref(counters), counters.size):
            return None
        return round(counters.peak / 1048576, 1)
    try:
        import resource
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    except (ImportError, OSError):
        return None
    return round(peak / (1048576 if sys.platform == 'darwin' else 1024), 1)


def timed(record, stage, operation, *args):
    start = time.perf_counter()
    result = operation(*args)
    record[stage + '_ms'] = round((time.perf_counter() - start) * 1000, 1)
    record['python_peak_after_' + stage + '_mib'] = peak_mib()
    return result


def write_metrics(path, record):
    descriptor = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, 'a', encoding='utf-8') as output:
        output.write(json.dumps(record, ensure_ascii=True) + '\n')


def _words(text):
    normalized = unicodedata.normalize('NFC', text.casefold())
    return ''.join(' ' if unicodedata.category(char).startswith('P') else char for char in normalized).split()


def _distance(reference, hypothesis):
    previous = list(range(len(hypothesis) + 1))
    for row, expected in enumerate(reference, 1):
        current = [row]
        for column, actual in enumerate(hypothesis, 1):
            current.append(min(current[-1] + 1, previous[column] + 1, previous[column - 1] + (actual != expected)))
        previous = current
    return previous[-1]


def accuracy(reference, hypothesis):
    expected, actual = _words(reference), _words(hypothesis)
    if not expected:
        raise ValueError('Accuracy needs a nonempty human reference transcript.')
    edits = _distance(expected, actual)
    characters = ''.join(expected)
    char_edits = _distance(characters, ''.join(actual))
    return {'reference_words': len(expected), 'word_edits': edits, 'wer': round(edits / len(expected), 4),
            'reference_chars': len(characters), 'char_edits': char_edits, 'cer': round(char_edits / len(characters), 4)}