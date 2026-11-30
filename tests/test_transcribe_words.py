"""Word timestamps from whisper.cpp's verbose_json are kept (precise cut points)."""
import json

from src.models import TranscriptSegment
from src.transcribe import parse_server_response

BODY = json.dumps({"segments": [
    {"start": 0.0, "end": 3.84, "text": " Wie läuft denn das?",
     "words": [{"word": " Wie", "start": 0.0, "end": 0.24}, {"word": " läuft", "start": 0.67, "end": 1.72},
               {"word": " denn", "start": 1.77, "end": 1.89}, {"word": " das?", "start": 1.89, "end": 1.99}]},
    {"start": 3.84, "end": 6.0, "text": " Ohne Wörter."},
]})


def test_server_response_keeps_words():
    segs = parse_server_response(BODY)
    assert segs[0][:3] == (0.0, 3.84, " Wie läuft denn das?")
    assert segs[0][3] == [[0.0, 0.24, "Wie"], [0.67, 1.72, "läuft"], [1.77, 1.89, "denn"], [1.89, 1.99, "das?"]]
    assert segs[1][3] is None


def test_segment_words_optional_and_json_roundtrip():
    old = TranscriptSegment(start=1.0, end=2.0, text="alt")  # transcript.json from before words
    assert old.words is None
    s = TranscriptSegment(start=1.0, end=2.0, text="neu", words=[[1.1, 1.5, "neu"]])
    assert TranscriptSegment(**json.loads(json.dumps(s.__dict__))) == s
