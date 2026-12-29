# Example lines

Lynewright does not know what you make. A line is only a list of steps, and each step uses an operation of an integration that you chose. These six complete lines show different kinds of work. Copy one, change the names, the addresses and the steps, and it is yours.

The first two use only integrations that come with Lynewright (enable them under **Integrations**). The others also use operations of your own: every contract that starts with `example.` is a placeholder for a tool that you connect. [Integrations](integrations-howto.md) shows how, and [Make it yours](make-it-yours.md) lists everything else you can change.

The lines are checked by an automated test, so they stay valid when the engine changes.

## Watch a public feed

Reads a public list of incidents, keeps the open ones that matter, and ends quietly when there are none. Start it every hour with an [automation rule](automation-rules.md).

```json
{
  "stages": [
    {
      "id": "read",
      "kind": "operation",
      "contract": "lynewright.tools.json_feed",
      "operation": "fetch_json",
      "args_template": {
        "urls": ["https://status.example.com/api/incidents.json"],
        "items_path": "incidents",
        "fields": {"name": "name", "state": "status", "level": "severity"},
        "on_error": "fail"
      }
    },
    {
      "id": "serious",
      "kind": "map",
      "items": "{{stages.read.output.items}}",
      "fields": {"name": "{{item.name}}", "level": "{{item.level}}"},
      "where": {"path": "level", "op": ">=", "value": 2},
      "sort": {"path": "level", "order": "desc"},
      "limit": 10
    },
    {
      "id": "any",
      "kind": "condition",
      "when": {"path": "stages.serious.output.items", "truthy": true, "action": "stop"}
    },
    {
      "id": "tell",
      "kind": "notify",
      "message_template": "Open incident: {{stages.serious.output.items.0.name}}"
    }
  ]
}
```

## Write a report and let a person approve it

Collects facts from a feed, asks your AI provider for a short report, waits for a person, and packs the approved report with its sources. Start it with the variable `topic`.

```json
{
  "stages": [
    {
      "id": "facts",
      "kind": "operation",
      "contract": "lynewright.tools.json_feed",
      "operation": "fetch_json",
      "args_template": {
        "urls": ["https://data.example.com/weekly.json"],
        "items_path": "",
        "fields": {"name": "name", "value": "value", "change": "change"},
        "max_items": 50,
        "on_error": "fail"
      }
    },
    {
      "id": "write",
      "kind": "operation",
      "contract": "lynewright.ai.writer",
      "operation": "generate_json",
      "timeout_seconds": 300,
      "args_template": {
        "instructions": "Write a short report on the topic. Use only the facts in the context. Say so when a fact is missing.",
        "context": {"topic": "{{run.vars.topic}}", "facts": "{{stages.facts.output.items}}"},
        "schema": {
          "type": "object",
          "properties": {
            "title": {"type": "string"},
            "summary": {"type": "string"},
            "points": {"type": "array", "items": {"type": "string"}}
          },
          "required": ["title", "summary", "points"],
          "additionalProperties": false
        }
      }
    },
    {
      "id": "review",
      "kind": "gate:review",
      "items_template": [
        {
          "label": "{{stages.write.output.document.title}}",
          "text": "{{stages.write.output.document.summary}}",
          "media_id": "{{stages.write.output.artifacts.0.artifact_id}}"
        }
      ]
    },
    {
      "id": "pack",
      "kind": "operation",
      "contract": "lynewright.media.package",
      "operation": "package_artifacts",
      "timeout_seconds": 120,
      "args_template": {
        "name": "weekly-report.zip",
        "artifacts": ["{{stages.write.output.artifacts.0}}", "{{stages.facts.output.artifacts.0}}"]
      }
    },
    {
      "id": "tell",
      "kind": "notify",
      "message_template": "The report {{stages.write.output.document.title}} is ready."
    }
  ]
}
```

## Check every page of a website

Runs one check per page, three at a time. When a page fails, the others go on, and only the failed ones are tried again. Start it with the variable `pages`, a list such as `[{"url": "https://www.example.com/"}]`.

```json
{
  "stages": [
    {
      "id": "check",
      "kind": "for_each",
      "items": "{{run.vars.pages}}",
      "contract": "example.website",
      "operation": "check_page",
      "input": {"url": "{{item.url}}"},
      "concurrency": 3,
      "max_items": 200,
      "on_item_error": "continue"
    },
    {
      "id": "weak",
      "kind": "map",
      "items": "{{stages.check.items}}",
      "fields": {"url": "{{item.url}}", "score": "{{item.score}}"},
      "where": {"path": "score", "op": "<", "value": 80},
      "sort": {"path": "score", "order": "asc"}
    },
    {
      "id": "save",
      "kind": "operation",
      "contract": "example.website",
      "operation": "save_table",
      "args_template": {"name": "weak-pages", "rows": "{{stages.weak.output.items}}"}
    },
    {
      "id": "tell",
      "kind": "notify",
      "message_template": "Checked {{stages.check.output.succeeded}} pages."
    }
  ]
}
```

## Read documents and send only the approved ones

Reads each document, lets a person accept or refuse every single one, and sends only the accepted ones to another system. Start it with the variable `documents`, a list of files stored in Lynewright.

```json
{
  "stages": [
    {
      "id": "extract",
      "kind": "for_each",
      "items": "{{run.vars.documents}}",
      "contract": "example.documents",
      "operation": "extract_fields",
      "input": {"media_id": "{{item.media_id}}"},
      "concurrency": 2,
      "max_items": 100
    },
    {
      "id": "review",
      "kind": "gate:review",
      "items_template": "{{stages.extract.items}}"
    },
    {
      "id": "send",
      "kind": "for_each",
      "items": "{{stages.review.output.approved}}",
      "contract": "example.accounting",
      "operation": "create_entry",
      "input": {"supplier": "{{item.supplier}}", "total": "{{item.total}}"},
      "max_items": 100
    },
    {
      "id": "tell",
      "kind": "notify",
      "message_template": "Sent {{stages.send.output.succeeded}} documents."
    }
  ]
}
```

## Launch a product with several projects

Five tools work on one goal. The first studies the market, the second checks your pages, your AI provider writes the ads, the third makes a picture for each, and the last starts only the ads that you accepted. Start it with the variables `product` and `pages`, a list such as `[{"url": "https://www.example.com/"}]`. [Combine projects](combine-projects.md) names open-source projects for each part.

```json
{
  "stages": [
    {
      "id": "market",
      "kind": "operation",
      "contract": "example.market",
      "operation": "search",
      "args_template": {"topic": "{{run.vars.product}}"}
    },
    {
      "id": "site",
      "kind": "for_each",
      "items": "{{run.vars.pages}}",
      "contract": "example.website",
      "operation": "check_page",
      "input": {"url": "{{item.url}}"},
      "concurrency": 3,
      "max_items": 20
    },
    {
      "id": "write",
      "kind": "operation",
      "contract": "lynewright.ai.writer",
      "operation": "generate_json",
      "timeout_seconds": 300,
      "args_template": {
        "instructions": "Write three short ads for the product. Use only the facts in the context. Describe one picture for each ad.",
        "context": {
          "product": "{{run.vars.product}}",
          "market": "{{stages.market.output.items}}",
          "pages": "{{stages.site.items}}"
        },
        "schema": {
          "type": "object",
          "properties": {
            "ads": {
              "type": "array",
              "items": {
                "type": "object",
                "properties": {
                  "headline": {"type": "string"},
                  "text": {"type": "string"},
                  "picture": {"type": "string"}
                },
                "required": ["headline", "text", "picture"],
                "additionalProperties": false
              }
            }
          },
          "required": ["ads"],
          "additionalProperties": false
        }
      }
    },
    {
      "id": "pictures",
      "kind": "for_each",
      "items": "{{stages.write.output.document.ads}}",
      "contract": "example.pictures",
      "operation": "make_ad",
      "input": {"headline": "{{item.headline}}", "text": "{{item.text}}", "picture": "{{item.picture}}"},
      "max_items": 10
    },
    {
      "id": "review",
      "kind": "gate:review",
      "items_template": "{{stages.pictures.items}}"
    },
    {
      "id": "launch",
      "kind": "for_each",
      "items": "{{stages.review.output.approved}}",
      "contract": "example.ads",
      "operation": "start_ad",
      "input": {"headline": "{{item.headline}}", "text": "{{item.text}}", "media_id": "{{item.media_id}}"},
      "max_items": 10
    },
    {
      "id": "tell",
      "kind": "notify",
      "message_template": "Started {{stages.launch.output.succeeded}} ads."
    }
  ]
}
```

## Watch the ads and stop the weak ones

The second half of the same goal. Reads the results, keeps the ads that cost too much for each sale, shows them to you, and stops only those that you accept. When all ads do well, it ends quietly. Start it every day with an [automation rule](automation-rules.md).

```json
{
  "stages": [
    {
      "id": "results",
      "kind": "operation",
      "contract": "example.ads",
      "operation": "read_results",
      "args_template": {"days": 7}
    },
    {
      "id": "weak",
      "kind": "map",
      "items": "{{stages.results.output.items}}",
      "fields": {"ad": "{{item.ad}}", "cost": "{{item.cost_per_sale}}"},
      "where": {"path": "cost", "op": ">", "value": 20},
      "sort": {"path": "cost", "order": "desc"},
      "limit": 10
    },
    {
      "id": "any",
      "kind": "condition",
      "when": {"path": "stages.weak.output.items", "truthy": true, "action": "stop"}
    },
    {
      "id": "look",
      "kind": "for_each",
      "items": "{{stages.weak.output.items}}",
      "contract": "example.ads",
      "operation": "show_ad",
      "input": {"ad": "{{item.ad}}"},
      "max_items": 10
    },
    {
      "id": "review",
      "kind": "gate:review",
      "items_template": "{{stages.look.items}}"
    },
    {
      "id": "stop",
      "kind": "for_each",
      "items": "{{stages.review.output.approved}}",
      "contract": "example.ads",
      "operation": "stop_ad",
      "input": {"ad": "{{item.ad}}"},
      "max_items": 10
    },
    {
      "id": "tell",
      "kind": "notify",
      "message_template": "Stopped {{stages.stop.output.succeeded}} weak ads."
    }
  ]
}
```

## Your own idea

Write the steps as a sentence first: *collect, check, make, let a person look, deliver*. Then:

1. Find the project that already does each step ([Combine projects](combine-projects.md)) and [connect it](integrations-howto.md). Nothing in the engine has to change for a new kind of work.
2. Describe the line to a [connected assistant](assistants.md), or write it as above. The check before saving names every wrong field.
3. Put a `gate:review` stage before anything that cannot be undone.
4. Try one run, then add a schedule or an event with an [automation rule](automation-rules.md).

[Production lines](lines.md) describes every kind of stage.
