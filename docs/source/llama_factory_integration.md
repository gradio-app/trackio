# LLaMA-Factory Integration

[LLaMA-Factory](https://github.com/hiyouga/LlamaFactory) trains through the Transformers `Trainer`, so it can report to Trackio in the same way as the [Transformers integration](transformers_integration). In addition to the training metrics, LLaMA-Factory updates `trackio.config` with its model, data, fine-tuning, and generation arguments.

## Installation

Install LLaMA-Factory from source, and install Trackio alongside it:

```bash
git clone --depth 1 https://github.com/hiyouga/LlamaFactory.git
cd LlamaFactory
pip install -e .
pip install trackio
```

## Usage

Set `report_to: trackio` and a `project` name in your training config. For example, in a copy of `examples/train_lora/qwen3_lora_sft.yaml`, change the output section to:

```yaml
### output
output_dir: saves/qwen3-4b/lora/sft
logging_steps: 10
save_steps: 500
overwrite_output_dir: true
report_to: trackio
project: my-project
run_name: qwen3-lora-sft
```

Then start training:

```bash
llamafactory-cli train examples/train_lora/qwen3_lora_sft.yaml
```

To log to a Hugging Face Space instead of locally, also set `trackio_space_id`:

```yaml
trackio_space_id: username/space_id
```

In the LLaMA Board GUI (`llamafactory-cli webui`), choose `trackio` in the `report_to` dropdown of the training tab and fill in the project name and Space ID under "Trackio Settings".

After training, view the results with:

```bash
trackio show --project "my-project"
```

For more details, see the [pull request that added the integration](https://github.com/hiyouga/LlamaFactory/pull/10165).
