# ZenML Integration

[ZenML](https://github.com/zenml-io/zenml) ships a `trackio` experiment tracker flavor. When a pipeline step uses it, ZenML calls `trackio.init()` before the step runs and `trackio.finish()` after it, so any `trackio.log()` call inside the step is recorded in a Trackio run. The run's config contains the ZenML pipeline name, step name, and pipeline run name.

## Installation

Install the ZenML Trackio integration, which requires `trackio>=0.20.0`:

```bash
pip install zenml
zenml integration install trackio -y
```

## Registering the Experiment Tracker

Register an experiment tracker with the `trackio` flavor and add it to a stack:

```bash
zenml experiment-tracker register trackio_tracker --flavor=trackio --project_name=my-project
zenml stack register trackio_stack -o default -a default -e trackio_tracker --set
```

`project_name` is the Trackio project that runs are logged to (it defaults to `zenml`). The tracker also accepts `space_id`, `dataset_id`, `bucket_id`, `server_url`, and `hf_token`, which are passed on to Trackio so that runs can be logged to a Hugging Face Space or a self-hosted Trackio server:

```bash
zenml experiment-tracker register trackio_tracker --flavor=trackio \
    --project_name=my-project --space_id=username/space_id
```

## Logging from a Step

Enable the tracker on a step with the `experiment_tracker` argument, then log with the regular Trackio API:

```python
import trackio
from zenml import pipeline, step
from zenml.client import Client
from zenml.integrations.trackio.flavors.trackio_experiment_tracker_flavor import (
    TrackioExperimentTrackerSettings,
)

experiment_tracker = Client().active_stack.experiment_tracker

trackio_settings = TrackioExperimentTrackerSettings(run_name="baseline")


@step(
    experiment_tracker=experiment_tracker.name,
    settings={"experiment_tracker": trackio_settings},
)
def train(epochs: int = 5) -> float:
    loss = 1.0
    for epoch in range(epochs):
        loss = 1.0 / (epoch + 1)
        trackio.log({"epoch": epoch, "loss": loss})
    return loss


@pipeline(enable_cache=False)
def training_pipeline():
    train()


if __name__ == "__main__":
    training_pipeline()
```

`TrackioExperimentTrackerSettings` is optional. Without a `run_name`, the Trackio run is named after the ZenML pipeline run and step. The other settings are `tags`, `resume`, `auto_sync`, `auto_freeze`, `log_gpu_metrics`, `publish_to_space`, and `publish_to_dataset`.

After the pipeline finishes, view the results with:

```bash
trackio show --project "my-project"
```

For more details, see the [ZenML Trackio documentation](https://docs.zenml.io/stacks/stack-components/experiment-trackers/trackio).
