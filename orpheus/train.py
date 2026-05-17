import torch
import os

os.environ.pop("HSA_OVERRIDE_GFX_VERSION", None)
os.environ.pop("HIP_VISIBLE_DEVICES", None)
os.environ["CUDA_VISIBLE_DEVICES"] = "0"

from transformers import AutoModelForCausalLM, AutoTokenizer, TrainingArguments, Trainer, DataCollatorForSeq2Seq
from peft import LoraConfig, get_peft_model
from datasets import load_from_disk

print("Loading tokenizer...")
tokenizer = AutoTokenizer.from_pretrained("canopylabs/orpheus-tts-0.1-pretrained")
if tokenizer.pad_token is None:
    tokenizer.pad_token = tokenizer.eos_token

print("Loading model...")
model = AutoModelForCausalLM.from_pretrained(
    "canopylabs/orpheus-tts-0.1-pretrained",
    dtype=torch.bfloat16,
    device_map={"": 0},
)
model.enable_input_require_grads()
print(f"Model loaded. VRAM: {torch.cuda.memory_allocated() / 1e9:.2f} GB")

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

print("Enabling gradient checkpointing...")
model.gradient_checkpointing_enable()

print("Loading tokenized dataset...")
dataset = load_from_disk("/var/mnt/hdd/tts-amd/orpheus/training_data/tokenized_dataset")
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
    learning_rate=2e-4,
    logging_steps=1,
    optim="adamw_torch",
    weight_decay=0.001,
    lr_scheduler_type="linear",
    seed=3407,
    output_dir="/var/mnt/hdd/tts-amd/orpheus/outputs",
    bf16=True,
    report_to="none",
    dataloader_num_workers=0,
)

trainer = Trainer(
    model=model,
    args=training_args,
    train_dataset=dataset,
    data_collator=data_collator,
)

trainer.train()

print("Saving LoRA adapters...")
model.save_pretrained("/var/mnt/hdd/tts-amd/orpheus/ignis_lora_adapters")
tokenizer.save_pretrained("/var/mnt/hdd/tts-amd/orpheus/ignis_lora_adapters")

print("Freeing GPU memory before merge...")
del model, trainer
torch.cuda.empty_cache()
import gc
gc.collect()

print("Merging LoRA into base model...")
from peft import AutoPeftModelForCausalLM
merged_model = AutoPeftModelForCausalLM.from_pretrained(
    "/var/mnt/hdd/tts-amd/orpheus/ignis_lora_adapters",
    dtype=torch.bfloat16,
    device_map={"": 0},
)
merged_model = merged_model.merge_and_unload()
merged_model.save_pretrained("/var/mnt/hdd/tts-amd/orpheus/ignis_model_merged")
tokenizer.save_pretrained("/var/mnt/hdd/tts-amd/orpheus/ignis_model_merged")

print("Training complete! Merged model saved to /var/mnt/hdd/tts-amd/orpheus/ignis_model_merged")
