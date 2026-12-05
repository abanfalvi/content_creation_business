from openrouter import OpenRouter

from podcast_generation.agents.models import track_call
from podcast_generation.services import llm_usage
from podcast_generation.settings import project_path
import os

TTS_MODEL = "fish-audio/s2.1-pro-free:free"



class VoiceAgentsTools:

    @staticmethod
    @track_call(name="openrouter.tts.create_speech", tags=["tts"], metadata={"model": TTS_MODEL})
    def generate_audio(speech_input: str, voice: str, output_path: str) -> str:
        """One script line as an mp3. Tracked as its own Opik span: the raw SDK call is invisible to the graph tracers."""
        with OpenRouter(
            api_key=os.getenv("OPENROUTER_API_KEY", ""),
        ) as open_router:

            res = open_router.tts.create_speech(input=speech_input, model=TTS_MODEL, response_format="mp3", speed=1, voice=voice)
            res.read()
            if not TTS_MODEL.endswith(":free"):  # a free model costs nothing: no need to look its calls up
                llm_usage.charge_generation(res.headers.get("x-generation-id"))  # the audio reply carries no price

            out = project_path(output_path)
            out.parent.mkdir(parents=True, exist_ok=True)
            with open(out, "wb") as f:
                f.write(res.content)
        return output_path
