"""Voicing a script: reading its turns, the run's own clip folder, and a turn that fails."""
import threading
from pathlib import Path

import pytest

from podcast_generation.agents.production_specialists import speech_generation as sg

VOICES = {"Jordan": "voice-j", "Dr. Sam": "voice-s"}


def write_script(tmp_path, text):
    path = tmp_path / "script.md"
    path.write_text(text, encoding="utf-8")
    return str(path)


# --- reading the turns ----------------------------------------------------------------------

def test_turns_are_read_in_order(tmp_path):
    script = write_script(tmp_path, "**Jordan:** Hello there.\n\n**Dr. Sam:** [curious] Hi.\n")
    assert sg.parse_turns(script) == [("Jordan", "Hello there."), ("Dr. Sam", "[curious] Hi.")]


def test_a_turn_runs_over_several_lines(tmp_path):
    script = write_script(tmp_path, "**Jordan:** First line.\nSecond line.\n\n**Dr. Sam:** Reply.")
    assert sg.parse_turns(script) == [("Jordan", "First line.\nSecond line."), ("Dr. Sam", "Reply.")]


def test_emphasis_inside_a_line_does_not_cut_the_turn_short(tmp_path):
    script = write_script(tmp_path, "**Jordan:** This is **really** important, and so is the rest.\n**Dr. Sam:** Agreed.")
    assert sg.parse_turns(script) == [
        ("Jordan", "This is really important, and so is the rest."), ("Dr. Sam", "Agreed.")]


def test_a_marker_in_the_middle_of_a_line_is_not_a_new_turn(tmp_path):
    script = write_script(tmp_path, "**Jordan:** He wrote **Note:** and left.")
    assert sg.parse_turns(script) == [("Jordan", "He wrote Note: and left.")]


def test_text_before_the_first_turn_and_empty_turns_are_ignored(tmp_path):
    script = write_script(tmp_path, "# Title\n\n**Jordan:**\n**Dr. Sam:** Hi.")
    assert sg.parse_turns(script) == [("Dr. Sam", "Hi.")]


# --- voicing ----------------------------------------------------------------------------------

class FakeClip:
    def __init__(self, label=""):
        self.label = label

    def __add__(self, other):
        return FakeClip(self.label + other.label)


class FakeAudio:
    """Stands in for pydub's AudioSegment: clips join as text, and `export` writes it."""

    @staticmethod
    def empty():
        return FakeClip()

    @staticmethod
    def silent(duration):
        return FakeClip("|")

    @staticmethod
    def from_mp3(path):
        return FakeClip(Path(path).read_text())


FakeClip.export = lambda self, path, format: Path(path).write_text(self.label)


@pytest.fixture()
def voicing(tmp_path, monkeypatch):
    """A fake voice that records its calls; `failures` maps a line to how many times voicing it fails first."""
    state = type("State", (), {"calls": [], "folders": set(), "failures": {}, "sleeps": []})()
    monkeypatch.setattr(sg, "TMP_DIR", tmp_path / "tmp")
    monkeypatch.setattr(sg, "get_audio_segment", lambda: FakeAudio)
    monkeypatch.setattr(sg.time, "sleep", state.sleeps.append)

    def generate_audio(speech_input, voice, output_path):
        state.calls.append((speech_input, voice, output_path))
        state.folders.add(Path(output_path).parent)
        if state.failures.get(speech_input, 0) > 0:
            state.failures[speech_input] -= 1
            raise ConnectionError("connection dropped")
        Path(output_path).write_text(speech_input)
        return output_path

    monkeypatch.setattr(sg.VoiceAgentsTools, "generate_audio", staticmethod(generate_audio))
    state.out = str(tmp_path / "episode.mp3")
    state.script = write_script(tmp_path, "**Jordan:** One.\n**Dr. Sam:** Two.\n**Jordan:** Three.")
    return state


def test_an_episode_joins_the_turns_in_order_with_each_speakers_voice(voicing):
    sg.build_episode(voicing.script, VOICES, voicing.out)
    assert Path(voicing.out).read_text() == "One.|Two.|Three.|"
    assert [(line, voice) for line, voice, _ in voicing.calls] == [("One.", "voice-j"), ("Two.", "voice-s"), ("Three.", "voice-j")]


def test_the_clips_are_kept_in_the_runs_own_folder_and_removed_after(voicing):
    sg.build_episode(voicing.script, VOICES, voicing.out)
    [folder] = voicing.folders
    assert folder.parent == sg.TMP_DIR and not folder.exists()
    assert list(sg.TMP_DIR.iterdir()) == []


def test_two_runs_at_once_do_not_share_clip_files(voicing, tmp_path):
    (tmp_path / "other").mkdir()
    other = write_script(tmp_path / "other", "**Jordan:** Other one.\n**Dr. Sam:** Other two.")
    results = {}

    def run(name, script):
        sg.build_episode(script, VOICES, str(tmp_path / f"{name}.mp3"))
        results[name] = Path(tmp_path / f"{name}.mp3").read_text()

    threads = [threading.Thread(target=run, args=("a", voicing.script)), threading.Thread(target=run, args=("b", other))]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results == {"a": "One.|Two.|Three.|", "b": "Other one.|Other two.|"}
    assert len(voicing.folders) == 2


def test_a_failed_turn_is_tried_again_and_the_episode_still_builds(voicing):
    voicing.failures["Two."] = sg.VOICE_ATTEMPTS - 1
    sg.build_episode(voicing.script, VOICES, voicing.out)
    assert Path(voicing.out).read_text() == "One.|Two.|Three.|"
    assert [line for line, _, _ in voicing.calls].count("Two.") == sg.VOICE_ATTEMPTS
    assert voicing.sleeps == [sg.VOICE_RETRY_SECONDS * 2 ** n for n in range(sg.VOICE_ATTEMPTS - 1)]


def test_a_turn_that_keeps_failing_names_itself_and_cleans_up(voicing):
    voicing.failures["Two."] = 99
    with pytest.raises(RuntimeError, match=r"Could not voice turn 2 of 3 \(Dr\. Sam\): connection dropped"):
        sg.build_episode(voicing.script, VOICES, voicing.out)
    assert [line for line, _, _ in voicing.calls].count("Two.") == sg.VOICE_ATTEMPTS
    assert "Three." not in [line for line, _, _ in voicing.calls]
    assert list(sg.TMP_DIR.iterdir()) == [] and not Path(voicing.out).exists()


def test_a_speaker_without_a_voice_is_refused_before_anything_is_voiced(voicing, tmp_path):
    script = write_script(tmp_path, "**Jordan:** One.\n**Stranger:** Two.")
    with pytest.raises(ValueError, match=r"Turn 2 of 2 is by 'Stranger'"):
        sg.build_episode(script, VOICES, voicing.out)
    assert voicing.calls == []


def test_a_script_without_turns_is_refused(voicing, tmp_path):
    with pytest.raises(ValueError, match="no turns"):
        sg.build_episode(write_script(tmp_path, "just prose"), VOICES, voicing.out)
    assert voicing.calls == []
