# Optuna Integration

[OptunaHub](https://hub.optuna.org/callbacks/trackio/) provides a `TrackioCallback` that logs [Optuna](https://github.com/optuna/optuna) studies to Trackio. For every completed trial it logs the suggested hyperparameters, the objective value, and the trial number.

## Installation

```bash
pip install optuna optunahub trackio
```

## Tracking a Study as a Single Run

By default, the whole study is logged as one Trackio run, with the trial number as the step:

```python
import optuna
import optunahub

module = optunahub.load_module("callbacks/trackio")
TrackioCallback = module.TrackioCallback


def objective(trial):
    x = trial.suggest_float("x", -10, 10)
    return (x - 2) ** 2


study = optuna.create_study(study_name="trackio-demo")
trackioc = TrackioCallback(project="my-optuna-study")
study.optimize(objective, n_trials=10, callbacks=[trackioc])
trackioc.finish()
```

The objective value is logged under the name `value`. Pass `metric_name` to change it, or a list of names for a multi-objective study. Call `trackioc.finish()` after `study.optimize()` to close the run.

## Tracking Each Trial as Its Own Run

With `as_multirun=True`, each trial becomes a separate Trackio run. In this mode, wrap the objective with the `track_in_trackio()` decorator, which also lets you call `trackio.log()` inside the objective:

```python
import optuna
import optunahub
import trackio

module = optunahub.load_module("callbacks/trackio")
TrackioCallback = module.TrackioCallback

trackioc = TrackioCallback(project="my-optuna-sweep", as_multirun=True)


@trackioc.track_in_trackio()
def objective(trial):
    x = trial.suggest_float("x", -10, 10)
    trackio.log({"distance_from_optimum": abs(x - 2)})
    return (x - 2) ** 2


study = optuna.create_study(study_name="trackio-multirun")
study.optimize(objective, n_trials=10, callbacks=[trackioc])
trackioc.finish()
```

## Configuring Space and Dataset

`TrackioCallback` accepts `space_id`, `dataset_id`, `private`, and `resume`, which are passed to [`init`], and a `trackio_kwargs` dictionary for any other [`init`] argument:

```python
trackioc = TrackioCallback(
    project="my-optuna-study",
    space_id="username/space_id",
)
```

After the study finishes, view the results with:

```bash
trackio show --project "my-optuna-study"
```

For more details, see the [TrackioCallback page on OptunaHub](https://hub.optuna.org/callbacks/trackio/).
