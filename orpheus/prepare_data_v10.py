#!/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python
"""v10 data prep: re-cut the ORIGINAL FFXV Ignis game audio into clips.

Recovered from the deleted v1 prepare_data.py (git 5103676^). v8 and v9
both lost their A/B to v7_2 while training solely on v7_2's own synthetic
output (self-distillation drift); v10 anchors the dataset with real,
non-self-generated audio again. Output goes to training_data_v10/original;
assemble_dataset_v10.py mixes it with v8's filtered synthetic vocab clips.
"""

import os
import sys
import csv
import traceback
import wave
import tempfile

import torch
import torchaudio
import numpy as np
from pydub import AudioSegment
from silero_vad import load_silero_vad, read_audio, get_speech_timestamps
import whisper
from transformers import pipeline as hf_pipeline
from datasets import Dataset, Audio, Features, Value
import soundfile as sf

SOURCE_AUDIO = "/home/akhil/Downloads/Final Fantasy XV_ All Ignis Voice Sounds.mp3"
OUTPUT_DIR = "/var/mnt/hdd/tts-amd/orpheus/training_data_v10/original"
CLIPS_DIR = os.path.join(OUTPUT_DIR, "clips")
METADATA_PATH = os.path.join(OUTPUT_DIR, "metadata.csv")
DATASET_PATH = os.path.join(OUTPUT_DIR, "raw_dataset")
SAMPLE_RATE = 24000
MIN_CLIP_S = 2.0
MAX_CLIP_S = 15.0
MIN_TEXT_LEN = 5

EMOTION_MAP = {
    "anger": "angry",
    "disgust": "disgust",
    "fear": "frustrated",
    "happiness": "excited",
    "sadness": "sad",
    "surprise": "surprise",
    "neutral": None,
}

os.makedirs(CLIPS_DIR, exist_ok=True)


def step1_vad_segmentation():
    """Use Silero VAD to detect speech segments in the source audio."""
    print("\n=== Step 1: Voice Activity Detection (Silero VAD) ===")
    print(f"Loading audio: {SOURCE_AUDIO}")

    audio = AudioSegment.from_mp3(SOURCE_AUDIO)
    audio = audio.set_channels(1).set_frame_rate(16000)

    tmp_wav = os.path.join(OUTPUT_DIR, "_tmp_16k.wav")
    audio.export(tmp_wav, format="wav")

    wav = read_audio(tmp_wav, sampling_rate=16000)

    vad_model = load_silero_vad()
    speech_ts = get_speech_timestamps(
        wav,
        vad_model,
        sampling_rate=16000,
        min_silence_duration_ms=300,
        min_speech_duration_ms=500,
    )

    os.remove(tmp_wav)

    segments = []
    for seg in speech_ts:
        start_ms = seg["start"] / 16
        end_ms = seg["end"] / 16
        duration_s = (end_ms - start_ms) / 1000.0
        if MIN_CLIP_S <= duration_s <= MAX_CLIP_S:
            segments.append((start_ms, end_ms, duration_s))

    print(f"VAD detected {len(speech_ts)} speech segments")
    print(f"After filtering ({MIN_CLIP_S}s-{MAX_CLIP_S}s): {len(segments)} segments")
    return audio, segments


def step2_extract_clips(audio, segments):
    """Extract clips from the audio based on VAD segments."""
    print("\n=== Step 2: Extracting clips ===")
    clips = []
    for i, (start_ms, end_ms, dur) in enumerate(segments):
        clip = audio[start_ms:end_ms]
        clips.append((i, clip, dur))
    print(f"Extracted {len(clips)} clips")
    return clips


def step3_whisper_filter(clips):
    """Transcribe clips with Whisper and filter out non-speech."""
    print("\n=== Step 3: Whisper transcription & filtering ===")
    print("Loading Whisper medium model...")
    whisper_model = whisper.load_model("medium")
    device_name = next(whisper_model.parameters()).device
    print(f"Whisper model loaded on: {device_name}")

    kept = []
    for idx, (i, clip, dur) in enumerate(clips):
        tmp_wav = os.path.join(OUTPUT_DIR, f"_tmp_clip_{i}.wav")
        try:
            clip.export(tmp_wav, format="wav")
            result = whisper_model.transcribe(tmp_wav, fp16=True)
            text = result["text"].strip()

            if len(text) < MIN_TEXT_LEN:
                continue
            if text in ("...", "..", ".", "-", "--", "(music)", "(applause)", "(laughs)"):
                continue
            if all(c in ".-_,;:!? " for c in text):
                continue

            kept.append((i, clip, dur, text))
        except Exception as e:
            print(f"  Warning: clip {i} transcription failed: {e}")
        finally:
            if os.path.exists(tmp_wav):
                os.remove(tmp_wav)

        if (idx + 1) % 50 == 0:
            print(f"  Transcribed {idx + 1}/{len(clips)} clips, kept {len(kept)} so far")

    print(f"Whisper filtered: {len(clips)} -> {len(kept)} clips")
    return kept


def step4_emotion_classification(clips_with_text):
    """Classify emotions using wav2vec2 SER model."""
    print("\n=== Step 4: Emotion classification ===")
    print("Loading SER model: ehcalabres/wav2vec2-lg-xlsr-en-speech-emotion-recognition")

    ser_pipe = hf_pipeline(
        "audio-classification",
        model="ehcalabres/wav2vec2-lg-xlsr-en-speech-emotion-recognition",
        device=0,
        top_k=7,
    )
    print("SER model loaded on GPU")

    results = []
    for idx, (i, clip, dur, text) in enumerate(clips_with_text):
        tmp_wav = os.path.join(OUTPUT_DIR, f"_tmp_clip_{i}.wav")
        try:
            clip.export(tmp_wav, format="wav")

            waveform, sr = torchaudio.load(tmp_wav)
            if sr != 16000:
                waveform = torchaudio.functional.resample(waveform, sr, 16000)
            audio_np = waveform.squeeze().numpy()

            preds = ser_pipe(audio_np, sampling_rate=16000)

            top_pred = max(preds, key=lambda x: x["score"])
            emotion_raw = top_pred["label"].lower()
            confidence = top_pred["score"]
            emotion_tag = EMOTION_MAP.get(emotion_raw)

            results.append((i, clip, dur, text, emotion_raw, confidence, emotion_tag))
        except Exception as e:
            print(f"  Warning: clip {i} emotion classification failed: {e}")
            results.append((i, clip, dur, text, "neutral", 0.0, None))
        finally:
            if os.path.exists(tmp_wav):
                os.remove(tmp_wav)

        if (idx + 1) % 50 == 0:
            print(f"  Classified {idx + 1}/{len(clips_with_text)} clips")

    print(f"Emotion classification complete: {len(results)} clips")
    return results


def step5_save_clips(results):
    """Convert clips to 24kHz mono 16-bit WAV and save."""
    print("\n=== Step 5: Saving clips as 24kHz mono 16-bit WAV ===")

    saved = []
    for i, clip, dur, text, emotion_raw, confidence, emotion_tag in results:
        filename = f"ignis_{i:04d}.wav"
        filepath = os.path.join(CLIPS_DIR, filename)

        clip_24k = clip.set_frame_rate(SAMPLE_RATE).set_channels(1).set_sample_width(2)
        clip_24k.export(filepath, format="wav")

        saved.append({
            "filename": filename,
            "filepath": filepath,
            "duration_s": dur,
            "text": text,
            "emotion_raw": emotion_raw,
            "emotion_confidence": confidence,
            "emotion_tag": emotion_tag,
        })

    print(f"Saved {len(saved)} clips to {CLIPS_DIR}")
    return saved


def step6_assemble_dataset(saved):
    """Assemble HuggingFace Dataset and save metadata CSV."""
    print("\n=== Step 6: Assembling HuggingFace Dataset ===")

    with open(METADATA_PATH, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["filename", "text", "emotion_raw", "emotion_confidence", "emotion_tag", "duration_s"])
        for item in saved:
            writer.writerow([
                item["filename"],
                item["text"],
                item["emotion_raw"],
                f"{item['emotion_confidence']:.4f}",
                item["emotion_tag"] or "",
                f"{item['duration_s']:.2f}",
            ])
    print(f"Metadata CSV saved to {METADATA_PATH}")

    dataset_rows = []
    for item in saved:
        tagged_text = item["text"]
        if item["emotion_tag"]:
            tagged_text = f"<{item['emotion_tag']}> {tagged_text}"
        dataset_rows.append({
            "text": tagged_text,
            "audio": item["filepath"],
            "source": "ignis_ffxv",
        })

    features = Features({
        "text": Value("string"),
        "audio": Audio(sampling_rate=SAMPLE_RATE),
        "source": Value("string"),
    })
    ds = Dataset.from_list(dataset_rows, features=features)
    ds.save_to_disk(DATASET_PATH)
    print(f"Dataset saved to {DATASET_PATH} ({len(ds)} samples)")


def print_summary(saved):
    print("\n" + "=" * 60)
    print("SUMMARY")
    print("=" * 60)
    print(f"Total clips generated: {len(saved)}")

    emotion_counts = {}
    for item in saved:
        tag = item["emotion_tag"] or "neutral"
        emotion_counts[tag] = emotion_counts.get(tag, 0) + 1

    print("\nEmotion distribution:")
    for emotion, count in sorted(emotion_counts.items(), key=lambda x: -x[1]):
        print(f"  {emotion}: {count} ({100 * count / len(saved):.1f}%)")

    total_dur = sum(item["duration_s"] for item in saved)
    print(f"\nTotal audio duration: {total_dur:.1f}s ({total_dur / 60:.1f} min)")
    print("=" * 60)


def main():
    try:
        print("Starting data preparation pipeline for Ignis (FFXV) voice")
        print(f"Source: {SOURCE_AUDIO}")
        print(f"Output: {OUTPUT_DIR}")

        audio, segments = step1_vad_segmentation()
        clips = step2_extract_clips(audio, segments)
        if not clips:
            print("No clips found after VAD segmentation. Exiting.")
            sys.exit(1)

        clips_with_text = step3_whisper_filter(clips)
        if not clips_with_text:
            print("No clips passed Whisper filtering. Exiting.")
            sys.exit(1)

        results = step4_emotion_classification(clips_with_text)
        saved = step5_save_clips(results)
        step6_assemble_dataset(saved)
        print_summary(saved)

    except Exception:
        print("\nFATAL ERROR in pipeline:")
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
