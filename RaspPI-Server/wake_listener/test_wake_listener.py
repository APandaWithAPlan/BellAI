import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import wave
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
RATE = 16000
SOUNDS = ["waking_up.wav", "listening.wav", "hang_up.wav", "connection_dropped.wav"]

FAKE_MODEL = '''
import os
class Model:
    """Stand-in wake word model that "hears" BellAi at the chunk numbers in FAKE_WAKE_AT."""
    def __init__(self, **kwargs):
        """Reads which chunks should score as BellAi."""
        self.n = 0
        self.wake_at = {int(x) for x in os.environ.get("FAKE_WAKE_AT", "25").split(",")}
    def predict(self, chunk):
        """Returns a high score on the chosen chunks and a low one otherwise."""
        self.n += 1
        return {"BellAi": 0.9 if self.n in self.wake_at else 0.01}
    def reset(self):
        """Nothing to reset in the stand-in."""
'''

FAKE_APLAY = '''#!/bin/sh
for last; do :; done
if [ "$2" = "-t" ]; then
  echo reply_stream >> "$FAKE_APLAY_LOG"
  sleep "${FAKE_REPLY_SECONDS:-0}"
  cat > "${FAKE_STREAM_OUT:-/dev/null}"
  exit 0
fi
basename "$last" >> "$FAKE_APLAY_LOG"
'''

FAKE_ARECORD = '''#!/bin/sh
if [ "$1" = "-l" ]; then echo "card 2: Kiyo [Razer Kiyo], device 0: USB Audio [USB Audio]"; exit 0; fi
exec ffmpeg -loglevel error -i "$FAKE_MIC_WAV" -f s16le -ar 16000 -ac 1 -
'''

FAKE_BLUETOOTHCTL = '''#!/bin/sh
echo "$*" >> "$FAKE_BT_LOG"
if [ "$1" = "connect" ]; then touch "$FAKE_BT_LOG.connected"; echo "Connection successful"; exit 0; fi
if [ -e "$FAKE_BT_LOG.connected" ]; then echo "Connected: yes"; else echo "Connected: no"; fi
'''


def write_wav(path, audio):
    """Saves 16 kHz mono audio as a .wav file."""
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(np.clip(audio, -32767, 32767).astype(np.int16).tobytes())


def noise(seconds):
    """Quiet background hiss."""
    return np.random.default_rng(0).normal(0, 30, int(seconds * RATE))


def speech(seconds):
    """A loud warbling tone that the listener treats as someone talking."""
    t = np.arange(int(seconds * RATE)) / RATE
    return 6000 * np.sin(2 * np.pi * 200 * t) * (0.6 + 0.4 * np.sin(2 * np.pi * 3 * t))


class FakeAPI(BaseHTTPRequestHandler):
    """Stand-in for api.py: /api/audio returns the next queued transcript and /api/chat a fixed reply."""

    transcripts = []
    chats = 0

    def log_message(self, *args):
        """Keeps the test output quiet."""

    def do_POST(self):
        """Reads the uploaded command and replies like api.py does, or with a short .wav for /speak."""
        self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/speak":
            write_wav(Path(tempfile.gettempdir()) / "fake_reply.wav", noise(3))
            body, kind = (Path(tempfile.gettempdir()) / "fake_reply.wav").read_bytes(), "audio/wav"
        elif self.path == "/api/audio":
            text = FakeAPI.transcripts.pop(0) if FakeAPI.transcripts else "What's the weather?"
            body, kind = json.dumps({"transcript": text}).encode(), "application/json"
        else:
            FakeAPI.chats += 1
            body, kind = json.dumps({"response": "It's sunny today."}).encode(), "application/json"
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class SoundSequence(unittest.TestCase):
    """Runs the real wake_listener.py with a fake mic, model, speaker and API, and checks which sounds play."""

    @classmethod
    def setUpClass(cls):
        """Starts the stand-in API once for all tests."""
        cls.api = HTTPServer(("127.0.0.1", 0), FakeAPI)
        threading.Thread(target=cls.api.serve_forever, daemon=True).start()
        cls.api_url = f"http://127.0.0.1:{cls.api.server_port}/api"

    @classmethod
    def tearDownClass(cls):
        """Stops the stand-in API."""
        cls.api.shutdown()

    def setUp(self):
        """Builds a throwaway copy of the listener folder with stand-in programs."""
        self.dir = Path(tempfile.mkdtemp())
        shutil.copy(HERE / "wake_listener.py", self.dir)
        for f in ("BellAi.onnx", "melspectrogram.onnx", "embedding_model.onnx"):
            (self.dir / f).touch()
        for s in SOUNDS:
            write_wav(self.dir / s, noise(0.1))
        pkg = self.dir / "fake" / "openwakeword"
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").touch()
        (pkg / "model.py").write_text(FAKE_MODEL)
        bin_dir = self.dir / "bin"
        bin_dir.mkdir()
        for name, text in (("aplay", FAKE_APLAY), ("arecord", FAKE_ARECORD), ("bluetoothctl", FAKE_BLUETOOTHCTL)):
            (bin_dir / name).write_text(text)
            (bin_dir / name).chmod(0o755)
        self.log = self.dir / "played.txt"
        self.env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", PYTHONPATH=str(self.dir / "fake"),
                        FAKE_APLAY_LOG=str(self.log), FAKE_BT_LOG=str(self.dir / "bt.txt"), NO_PROXY="127.0.0.1", no_proxy="127.0.0.1")

    def tearDown(self):
        """Removes the throwaway folder."""
        shutil.rmtree(self.dir, ignore_errors=True)

    def run_listener(self, audio, *extra):
        """Runs the listener on the given audio and returns (sounds played in order, printed output)."""
        mic = self.dir / "mic.wav"
        write_wav(mic, audio)
        out = subprocess.run([sys.executable, str(self.dir / "wake_listener.py"), "--wav", str(mic),
                              "--api", self.api_url, *extra],
                             capture_output=True, text=True, env=self.env, timeout=60).stdout
        time.sleep(0.5)
        played = self.log.read_text().split() if self.log.exists() else []
        return played, out

    def test_command_answered(self):
        """BellAi then a spoken command: waking_up, listening, hang_up, and the reply is printed."""
        played, out = self.run_listener(np.concatenate([noise(2.3), speech(1.5), noise(3)]))
        self.assertEqual(played, ["waking_up.wav", "listening.wav", "hang_up.wav"])
        self.assertIn("You said: What's the weather?", out)
        self.assertIn("BellAi: It's sunny today.", out)

    def test_reply_spoken(self):
        """With --tts the reply is fetched from the voice server's /speak and played after hang_up."""
        played, out = self.run_listener(np.concatenate([noise(2.3), speech(1.5), noise(3)]),
                                        "--tts", self.api_url.removesuffix("/api"))
        self.assertEqual(played, ["waking_up.wav", "listening.wav", "hang_up.wav", "reply_stream"])
        self.assertNotIn("couldn't speak", out)

    def test_interrupt_reply(self):
        """Saying BellAi over the spoken reply cuts it off, plays the listening chime in the same stream, and listens
        for a new command."""
        stream = self.dir / "stream.raw"
        self.env.update(FAKE_WAKE_AT="25,30", FAKE_REPLY_SECONDS="1", FAKE_STREAM_OUT=str(stream))
        played, out = self.run_listener(np.concatenate([noise(2.3), speech(1.5), noise(9)]),
                                        "--tts", self.api_url.removesuffix("/api"))
        self.assertIn("Heard BellAi over the reply", out)
        self.assertEqual(played, ["waking_up.wav", "listening.wav", "hang_up.wav", "reply_stream", "hang_up.wav"])
        self.assertIn("No command heard", out)
        chime = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(self.dir / "listening.wav"), "-ar", "48000",
                                "-ac", "1", "-f", "s16le", "-"], capture_output=True, check=True).stdout
        sent = stream.read_bytes()
        self.assertTrue(sent.endswith(chime), "the listening chime should be the last thing in the reply stream")
        self.assertLess(len(sent), 3 * 48000 * 2, "the reply should have been cut off")

    def test_stop_command(self):
        """Saying "BellAi, stop." over the spoken reply cuts it off and asks the AI nothing new."""
        self.env.update(FAKE_WAKE_AT="25,30", FAKE_REPLY_SECONDS="1")
        FakeAPI.transcripts, FakeAPI.chats = ["What's the weather?", "BellAi, stop."], 0
        played, out = self.run_listener(np.concatenate([noise(2.3), speech(1.5), noise(1.6), speech(1), noise(3)]),
                                        "--tts", self.api_url.removesuffix("/api"))
        self.assertIn("Heard BellAi over the reply", out)
        self.assertIn("You said: BellAi, stop.", out)
        self.assertIn("Stopped", out)
        self.assertEqual(FakeAPI.chats, 1)
        self.assertEqual(played, ["waking_up.wav", "listening.wav", "hang_up.wav", "reply_stream", "hang_up.wav"])

    def test_stop_phrases(self):
        """Short stop commands are caught; questions that only mention stopping are still sent to the AI."""
        sys.argv, sys.dont_write_bytecode = ["wake_listener.py"], True
        sys.path.insert(0, str(HERE))
        from wake_listener import is_stop
        for text in ("Stop.", "BellAi, stop.", "Bella stop", "Okay, stop!", "Stop talking.", "stop! stop!", "Stop, stop, stop.",
                     "Never mind, never mind.", "Cancel.", "Oh, I can't have it.\nStop."):
            self.assertTrue(is_stop(text), text)
        for text in ("", "What's the next bus stop?", "How do I stop my sink from leaking?", "Stop sign colors", "Stop. Tell me about dogs."):
            self.assertFalse(is_stop(text), text)

    def test_speaker_connects(self):
        """With --speaker, a disconnected Bluetooth speaker is connected before the startup sound plays."""
        played, out = self.run_listener(np.concatenate([noise(2.3), speech(1.5), noise(3)]),
                                        "--speaker", "78:66:F3:56:5C:23")
        self.assertIn("connect 78:66:F3:56:5C:23", (self.dir / "bt.txt").read_text())
        self.assertIn("Bluetooth speaker 78:66:F3:56:5C:23 connected", out)
        self.assertEqual(played, ["waking_up.wav", "listening.wav", "hang_up.wav"])

    def test_nothing_said(self):
        """BellAi then silence: hang_up still plays after the 4 s wait, and nothing is sent."""
        played, out = self.run_listener(np.concatenate([noise(2.3), noise(6)]))
        self.assertEqual(played, ["waking_up.wav", "listening.wav", "hang_up.wav"])
        self.assertIn("No command heard", out)
        self.assertNotIn("Sending", out)

    def test_server_offline(self):
        """BellAi with the AI server offline: listening, then connection_dropped, and no hang_up."""
        played, out = self.run_listener(np.concatenate([noise(2.3), speech(1.5), noise(3)]),
                                        "--server", "http://127.0.0.1:9")
        self.assertEqual(played, ["waking_up.wav", "listening.wav", "connection_dropped.wav"])
        self.assertIn("connection dropped", out)

    def test_missing_sounds(self):
        """With no sound files the listener still works and falls back to its built-in chime."""
        for s in SOUNDS:
            (self.dir / s).unlink()
        played, out = self.run_listener(np.concatenate([noise(2.3), speech(1.5), noise(3)]))
        self.assertEqual(played, ["bellai_chime.wav"])
        self.assertIn("You said: What's the weather?", out)
        self.assertIn("BellAi: It's sunny today.", out)

    def test_mic_gain(self):
        """A Razer Kiyo mic is picked up by name and gets gain 7."""
        self.env["FAKE_MIC_WAV"] = str(self.dir / "mic.wav")
        write_wav(self.dir / "mic.wav", noise(1))
        out = subprocess.run([sys.executable, str(self.dir / "wake_listener.py"), "--scores"],
                             capture_output=True, text=True, env=self.env, timeout=30).stdout
        self.assertIn("Listening on Razer Kiyo", out)
        self.assertIn("(gain 7)", out)


@unittest.skipUnless(os.environ.get("BELLAI_HW_TEST") == "1", "set BELLAI_HW_TEST=1 to play the sounds on the real speakers")
class SpeakerCheck(unittest.TestCase):
    """Plays each sound file on the Pi's real default speaker and reports any playback error."""

    def test_each_sound_plays(self):
        """Every sound file opens and plays on the default output."""
        for s in SOUNDS:
            with self.subTest(sound=s):
                r = subprocess.run(["aplay", "-q", str(HERE / s)], capture_output=True, text=True)
                hint = " (error 524: the screen on that HDMI port doesn't accept audio)" if "524" in r.stderr else ""
                self.assertEqual(r.returncode, 0, r.stderr.strip() + hint)



if __name__ == "__main__":
    unittest.main(verbosity=2)
