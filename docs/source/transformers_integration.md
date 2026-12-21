# Transformers Integration

Trackio integrates natively with Transformers so you can log metrics with minimal setup. Ensure you have a recent version of `transformers` installed (version 5.15.0 or higher). The examples on this page were tested with `transformers` 5.15.0 and 5.27.1 and `trackio` 0.47.0.

```python
import numpy as np
from datasets import Dataset
from transformers import Trainer, AutoModelForCausalLM, TrainingArguments

# Create a fake dataset
data = np.random.randint(0, 1000, (8192, 64)).tolist()
dataset = Dataset.from_dict({"input_ids": data, "labels": data})

# Train a model using the Trainer API
trainer = Trainer(
    model=AutoModelForCausalLM.from_pretrained("Qwen/Qwen3-0.6B"),
    args=TrainingArguments(report_to="trackio", run_name="Qwen3-0.6B-training"),
    train_dataset=dataset,
)
trainer.train()
```

## Logging Evaluation Metrics

The example above only passes a training dataset, so Trackio only receives `train/` metrics such as `train/loss`. Evaluation metrics are logged whenever the `Trainer` runs evaluation: pass an `eval_dataset` and set `eval_strategy` in your [`~transformers.TrainingArguments`]:

```python
splits = dataset.train_test_split(test_size=0.1)

trainer = Trainer(
    model=AutoModelForCausalLM.from_pretrained("Qwen/Qwen3-0.6B"),
    args=TrainingArguments(
        report_to="trackio",
        run_name="Qwen3-0.6B-training",
        eval_strategy="steps",
        eval_steps=100,
    ),
    train_dataset=splits["train"],
    eval_dataset=splits["test"],
)
trainer.train()
```

Each evaluation is logged under the `eval/` prefix (for example `eval/loss`), along with any metrics returned by your `compute_metrics` function, so they appear in their own group in the dashboard. If you call `trainer.predict()` after `trainer.train()`, its metrics are logged to the same run under `test/`.

## Configuring Project and Space

Set the project and space ID directly in your [`~transformers.TrainingArguments`]:

```python
from transformers import TrainingArguments

args = TrainingArguments(
    report_to="trackio",
    run_name="my-run",
    project="my-project",
    trackio_space_id="username/space_id",
)
```

<iframe 
    src="https://trackio-documentation.hf.space/?project=transformers-integration&sidebar=hidden" 
    style="width: 100%; border:0;" 
    height="1530">
</iframe>
