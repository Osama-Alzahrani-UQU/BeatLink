"""List audio endpoints so the cable and microphone can be confirmed."""
import soundcard as sc

for speaker in sc.all_speakers():
    print(f"SPEAKER  {speaker.name}  [{speaker.id}]")
for microphone in sc.all_microphones(include_loopback=True):
    print(f"CAPTURE  {microphone.name}  [{microphone.id}]")

default_speaker = sc.default_speaker()
default_mic = sc.default_microphone()
print(f"DEFAULT_OUT  {default_speaker.name if default_speaker else 'none'}")
print(f"DEFAULT_MIC  {default_mic.name if default_mic else 'none'}")

cable = [s for s in sc.all_speakers() if "cable" in s.name.lower()]
print(f"CABLE_FOUND  {cable[0].name if cable else 'none'}")
