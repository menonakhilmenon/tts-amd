import os
os.environ["CUDA_VISIBLE_DEVICES"] = ""
os.environ["HIP_VISIBLE_DEVICES"] = ""
import torch
from transformers import AutoTokenizer
from peft import AutoPeftModelForCausalLM

LORA = "/var/mnt/hdd/tts-amd/orpheus/ignis_lora_adapters_v11"
OUT = "/var/mnt/hdd/tts-amd/orpheus/ignis_model_merged_v11"

print("Merging LoRA into base model (CPU-only process)...")
m = AutoPeftModelForCausalLM.from_pretrained(LORA, dtype=torch.bfloat16, device_map="cpu")
m = m.merge_and_unload()
m.save_pretrained(OUT)
AutoTokenizer.from_pretrained(LORA).save_pretrained(OUT)
print(f"Merged model saved to {OUT}")
