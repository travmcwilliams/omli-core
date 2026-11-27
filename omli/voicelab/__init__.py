"""Voice Lab: find spoken bands, hold a script, mux local TTS onto a silent picture.

Domain (catalog roots, silence thresholds, default voice) lives in packs/voicelab.yaml.
"""

from omli.voicelab.replace import mix_voice, synth_lines
from omli.voicelab.speech import detect_speech, has_audio
from omli.voicelab.timeline import map_bands, stitch_timeline

__all__ = [
    "detect_speech",
    "has_audio",
    "map_bands",
    "mix_voice",
    "stitch_timeline",
    "synth_lines",
]
