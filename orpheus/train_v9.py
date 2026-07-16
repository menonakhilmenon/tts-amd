# v9: identical to train_v8.py except num_train_epochs 5 -> 3 and _v9
# output paths. v8 lost the A/B to v7_2 (27/40 vs 31/40 clean, worse word
# mangling); with 186 clips and a 0.54 final-epoch loss, overfitting is
# the cheapest hypothesis to test — one knob turned, same dataset
# (training_data_v8/tokenized_dataset, already on disk).
import torch
import os

os.environ.pop("HSA_OVERRIDE_GFX_VERSION", None)
os.environ.pop("HIP_VISIBLE_DEVICES", None)
os.environ["CUDA_VISIBLE_DEVICES"] = "0"

from transformers import AutoModelForCausalLM, AutoTokenizer, TrainingArguments, Trainer, DataCollatorForSeq2Seq
from peft import LoraConfig, get_peft_model
from datasets import load_from_disk

MODEL_NAME = "canopylabs/orpheus-3b-0.1-ft"
DATASET_PATH = "/var/mnt/hdd/tts-amd/orpheus/training_data_v8/tokenized_dataset"
LORA_OUTPUT = "/var/mnt/hdd/tts-amd/orpheus/ignis_lora_adapters_v9"
MERGED_OUTPUT = "/var/mnt/hdd/tts-amd/orpheus/ignis_model_merged_v9"

print("Loading tokenizer...")
tokenizer = AutoTokenizer.from_pretrained(MODEL_NAME)
if tokenizer.pad_token is None:
    tokenizer.pad_token = tokenizer.eos_token

print("Loading model on CPU (ROCm gfx1201 training instability workaround)...")
model = AutoModelForCausalLM.from_pretrained(
    MODEL_NAME,
    dtype=torch.bfloat16,
    device_map="cpu",
)
model.enable_input_require_grads()

print("Adding LoRA adapters...")
lora_config = LoraConfig(
    r=32,
    lora_alpha=64,
    target_modules=["q_proj", "k_proj", "v_proj", "o_proj",
                     "gate_proj", "up_proj", "down_proj"],
    lora_dropout=0,
    bias="none",
    task_type="CAUSAL_LM",
    use_rslora=True,
)
model = get_peft_model(model, lora_config, autocast_adapter_dtype=False)
model.print_trainable_parameters()

print("Skipping gradient checkpointing (CPU training)...")
print(f"Model device: {model.device}")

print("Loading tokenized dataset...")
dataset = load_from_disk(DATASET_PATH)
dataset = dataset.remove_columns(["text", "audio", "source"])
print(f"Dataset size: {len(dataset)} examples")
print(f"Dataset columns: {dataset.column_names}")

data_collator = DataCollatorForSeq2Seq(tokenizer=tokenizer, model=model, padding=True)

print("Starting training...")
training_args = TrainingArguments(
    per_device_train_batch_size=1,
    gradient_accumulation_steps=4,
    warmup_steps=5,
    num_train_epochs=3,
    learning_rate=1e-4,
    logging_steps=1,
    optim="adamw_torch",
    weight_decay=0.001,
    lr_scheduler_type="linear",
    seed=3407,
    output_dir="/var/mnt/hdd/tts-amd/orpheus/outputs_v9",
    bf16=True,
    use_cpu=True,
    report_to="none",
    dataloader_num_workers=0,
    group_by_length=True,
    dataloader_pin_memory=False,
)

trainer = Trainer(
    model=model,
    args=training_args,
    train_dataset=dataset,
    data_collator=data_collator,
)

trainer.train()

print("Saving LoRA adapters...")
model.save_pretrained(LORA_OUTPUT)
tokenizer.save_pretrained(LORA_OUTPUT)

print("Freeing GPU memory before merge...")
del model, trainer
torch.cuda.empty_cache()
import gc
gc.collect()

print("Merging LoRA into base model on CPU...")
from peft import AutoPeftModelForCausalLM
merged_model = AutoPeftModelForCausalLM.from_pretrained(
    LORA_OUTPUT,
    dtype=torch.bfloat16,
    device_map="cpu",
)
merged_model = merged_model.merge_and_unload()
merged_model.save_pretrained(MERGED_OUTPUT)
tokenizer.save_pretrained(MERGED_OUTPUT)

print(f"Training complete! Merged model saved to {MERGED_OUTPUT}")
