# Flyte Integration

The `flyteplugins-trackio` plugin for the [Flyte](https://github.com/flyteorg/flyte-sdk) SDK manages a Trackio run around a Flyte task. Its `trackio_init` decorator calls `trackio.init()` before the task executes and finishes the run afterwards, and `get_trackio_run()` returns the active run so you can log metrics from the task.

## Installation

```bash
pip install flyteplugins-trackio
```

## Usage

Decorate a task with `@trackio_init`, placed above `@env.task`, and pass the Trackio settings through the run context with `trackio_config()`:

```python
import flyte
from flyteplugins.trackio import get_trackio_run, trackio_config, trackio_init

env = flyte.TaskEnvironment(name="trackio-example")


@trackio_init
@env.task
def train(epochs: int) -> float:
    run = get_trackio_run()
    loss = 1.0
    for epoch in range(epochs):
        loss = 1.0 / (epoch + 1)
        run.log({"epoch": epoch, "loss": loss})
    return loss


if __name__ == "__main__":
    flyte.init()
    cfg = trackio_config(project="my-project", config={"epochs": 5})
    flyte.with_runcontext(mode="local", custom_context=cfg.to_dict()).run(
        train, epochs=5
    )
```

This example runs the task locally. After it finishes, view the results with:

```bash
trackio show --project "my-project"
```

## Configuring Project and Space

`trackio_config()` accepts the following [`init`] arguments: `project`, `name`, `group`, `space_id`, `dataset_id`, `bucket_id`, `server_url`, `config`, `resume`, `auto_log_gpu`, `gpu_log_interval`, `auto_log_cpu`, and `cpu_log_interval`. You can also pass arguments directly to the decorator, where they take precedence over the values from `trackio_config()`:

```python
@trackio_init(project="my-project", space_id="username/space_id")
@env.task
def train(epochs: int) -> float:
    ...
```

The decorator also attaches a "Trackio" link to the task in the Flyte UI. It points to the self-hosted server when `server_url` is set, or to the Space when `space_id` is set.

For more details, see the [Flyte Trackio plugin reference](https://www.union.ai/docs/v2/flyte/api-reference/integrations/trackio/).
