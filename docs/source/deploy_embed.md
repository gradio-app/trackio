# Deploying and Embedding Dashboards

## Deploying to Hugging Face Spaces

When calling [`init`], by default the service will run locally and store project data on the local machine.

But if you pass a `space_id` to [`init`], like:

```py
trackio.init(project="my-project", space_id="orgname/space_id")
```

or

```py
trackio.init(project="my-project", space_id="username/space_id")
```

it will use an existing or automatically deploy a new Hugging Face Space as needed. You should be logged in with the `huggingface-cli` locally and your token should have write permissions to create the Space.

## Syncing Local Projects to Spaces

If you've been logging locally and want to upload your data to a Space after the fact, use `sync`:

```py
trackio.sync(project="my-project", space_id="username/space_id")
```

Or from the CLI:

```sh
trackio sync --project "my-project" --space-id "username/space_id"
```

By default, `sync` deploys a **Gradio Space** with a live server. You can also deploy a **static Space** that reads from an HF Bucket (no server needed):

```py
trackio.sync(project="my-project", space_id="username/space_id", sdk="static")
```

```sh
trackio sync --project "my-project" --space-id "username/space_id" --sdk static
```

Static Spaces are lightweight and free — they serve a read-only dashboard backed by Parquet files in an HF Bucket. Because the dashboard runs entirely in the browser, static Trackio Spaces require public snapshot data and do not support `private=True`. Use the default Gradio Space (`sdk="gradio"`) for private dashboards.

## Freezing a Space Snapshot

If you have a live Gradio Space and want to create a read-only static snapshot of a project's data, use `freeze`:

```py
trackio.freeze(space_id="username/my-space", project="my-project")
```

Or from the CLI:

```sh
trackio freeze --space-id "username/my-space" --project "my-project"
```

This creates a new static Space (by default named `{space_id}_static`) containing a snapshot of the project's data from the source Space's bucket. The original Space is not modified.

Note that`freeze()` is a one-time snapshot. If new metrics are later uploaded to the original Gradio Space, the frozen static Space will not update automatically.
The source Gradio Space can use a private bucket, but the frozen static snapshot is public data. `freeze(private=True)` is not supported; use a Gradio Space if the frozen dashboard must stay private.

You can customize the destination:

```py
trackio.freeze(
    space_id="username/my-space",
    project="my-project",
    new_space_id="username/my-snapshot",
)
```

> **Note:** `freeze()` requires the source to be a Gradio Space with a bucket mounted at `/data`. If the destination Space already exists and is not a Trackio static Space, `freeze()` will refuse to overwrite it.

## Embedding a Trackio Dashboard

One of the reasons we created `trackio` was to make it easy to embed live dashboards on websites, blog posts, or anywhere else you can embed a website.

![image](https://github.com/user-attachments/assets/77f1424b-737b-4f04-b828-a12b2c1af4ef)

If your Trackio dashboard is hosted on Spaces, you can embed it anywhere using an `<iframe>`:

```html
<iframe src="https://username-space_id.hf.space"></iframe>
```

You can also filter the dashboard to display only specific projects or metrics using query parameters. Supported parameters include:

* `project` (string): Show only a specific project.
* `metrics` (comma-separated list): Show only specific metrics, e.g., `train_loss,train_accuracy`.
* `run_filter` (string): Set the initial value of the **Run Filter**, a regular expression matched against run names, e.g., `baseline|exp-.*`. Applied to the project named by `project`.
* `config_filter` (JSON string): Set the initial **Config filters**, which keep only the runs whose configuration matches (see [Filtering Runs](manage.md#filtering-runs)). The value is a URL-encoded JSON list of groups, where each group is a list of `{"key", "operator", "value"}` conditions and `key` is itself the JSON-encoded path to the config key. For example, `[[{"key":"[\"optimizer\",\"lr\"]","operator":">","value":"0.001"}]]` keeps the runs whose `optimizer.lr` is greater than `0.001`. Applied to the project named by `project`.
* `sidebar` (string, `"auto"`, `"visible"`, `"collapsed"`, or `"hidden"`):

  * `"auto"` opens or collapses the sidebar based on the viewport width and is the default.
  * `"visible"` starts with the full sidebar open.
  * `"collapsed"` starts with only the narrow rail.
  * `"hidden"` hides the sidebar completely.

  Explicit modes are not changed when the viewport is resized.
* `footer` (string, `"false"`): When set to `"false"`, hides the Gradio footer. By default, the footer is visible.
* `xmin` (number): Set the initial minimum value for the x-axis limits across all metrics plots.
* `xmax` (number): Set the initial maximum value for the x-axis limits across all metrics plots.
* `smoothing` (number): Set the initial value of the smoothing slider (0-100, where 0 = no smoothing).
* `plots_per_row` (`auto` or integer from 1 to 6): Set the initial value of the **Plots per row** control. The default is `auto`, which fits plots to the available width.
* `accordion` (string, `"hidden"`): When set to `"hidden"`, hides the section header accordions around metric groups. By default, section headers are visible.

You can customize your `<iframe>` using standard attributes such as `width`, `height`, and `style`. For more details, see [MDN Web Docs: `<iframe>`](https://developer.mozilla.org/en-US/docs/Web/HTML/Reference/Elements/iframe). For example:

```html
<iframe 
    src="https://trackio-documentation.hf.space/?project=my-project&metrics=train_loss,train_accuracy&sidebar=hidden" 
    width="600" 
    height="630" 
    style="border:0;">
</iframe>
```

<iframe 
    src="https://trackio-documentation.hf.space/?project=my-project&metrics=train_loss,train_accuracy&sidebar=hidden" 
    width="600" 
    height="630" 
    style="border:0;">
</iframe>
