"""Alfred's voice: wake word, speech-to-text and Piper text-to-speech (spec section 11).

Two halves share this package:

* **Speech server** (:mod:`voice.server`) runs in the ``voice`` container on the
  internal ``net_voice`` network, reachable only by the orchestrator. It turns
  audio into text (faster-whisper) and text into speech (Piper). It has no
  internet access and no microphone.
* **Listener** (:mod:`voice.main`) runs natively on the Windows laptop, because
  Docker Desktop containers can't use the mic or speakers. It waits for the wake
  word, records one request, sends it to the orchestrator and plays the reply.

Heavy libraries are imported lazily inside each module so that the listener
never needs faster-whisper or Piper, and the server never needs sounddevice.
"""
