# Querying a MongoDB Ontology Collection from Databricks with `$graphLookup`

This guide walks through how to traverse an ontology dataset stored in MongoDB directly from Databricks using `$graphLookup`—without duplicating or ingesting the collection into Delta Lake.

---

## Step 1: Prepare MongoDB (Indexing & Network Access)

Before connecting from Databricks, ensure MongoDB can execute recursive lookups efficiently and accept incoming connections.

1. **Index the `connectToField`:**
   `$graphLookup` performs repeated lookups against `connectToField` on every recursive hop. Ensure that target field (e.g., `_id` or `node_id`) is indexed in MongoDB to avoid a collection scan on each hop:
   ```javascript
   db.ontology_nodes.createIndex({ "node_id": 1 });
   ```
2. **Index Filter Fields (Optional):**
   If you plan to filter starting nodes with a `$match` stage (e.g., by `domain` or `version`), index those fields as well.
3. **Configure Network Connectivity:**
   * **MongoDB Atlas:** Add your Databricks cluster's NAT Gateway / outbound static IPs to **Network Access → IP Access List**, or configure **VPC Peering / AWS PrivateLink / Azure Private Link**.
   * **Self-Managed MongoDB:** Allow inbound traffic on port `27017` (or your configured port) from the Databricks subnet security group.
4. **Store Credentials Securely:**
   Save your MongoDB connection URI (`mongodb+srv://...`) in a Databricks Secret Scope so it is never hardcoded in notebooks:
   ```bash
   databricks secrets create-scope mongo
   databricks secrets put-secret mongo uri
   ```

---

## Step 2: Install the MongoDB Spark Connector on Databricks

Use the official **MongoDB Connector for Apache Spark (v10+)** so Spark can push the aggregation pipeline down to the MongoDB server.

1. Open your Databricks workspace and navigate to **Compute** → select your target cluster → **Libraries**.
2. Click **Install New** → select **Maven**.
3. Enter the Maven coordinates matching your cluster's Scala runtime version (for Scala 2.12):
   ```text
   org.mongodb.spark:mongo-spark-connector_2.12:10.4.0
   ```
4. Click **Install** and restart/start the cluster if needed until the library status shows **Installed**.

---

## Step 3: Execute `$graphLookup` via Pipeline Pushdown (Full / Filtered Graph)

Use this approach when joining a Databricks Delta table against a broad slice of the MongoDB ontology. MongoDB executes the recursive traversal locally on its own cluster and streams only the resolved DataFrame back to Databricks.

```python
import json

# 1. Define the $graphLookup pipeline to execute inside MongoDB
pipeline = [
    # Optional: filter down to relevant root/branch nodes before traversing
    {"$match": {"domain": "supply_chain"}},
    {
        "$graphLookup": {
            "from": "ontology_nodes",          # Target collection in MongoDB
            "startWith": "$parent_id",         # Field to begin traversal from
            "connectFromField": "parent_id",   # Outgoing recursive link field
            "connectToField": "_id",           # Indexed target field to match against
            "as": "ancestors",                 # Output array of traversed nodes
            "maxDepth": 5,                     # Guardrail against deep/cyclic graphs
            "depthField": "hierarchy_level"    # Optional: records hop distance
        }
    },
    # 2. Project only required fields to minimize network transfer to Databricks
    {
        "$project": {
            "_id": 1,
            "label": 1,
            "ancestors._id": 1,
            "ancestors.label": 1,
            "ancestors.hierarchy_level": 1
        }
    }
]

# 3. Read from MongoDB with aggregation pipeline pushdown (no full collection copy)
ontology_df = (
    spark.read.format("mongodb")
    .option("connection.uri", dbutils.secrets.get(scope="mongo", key="uri"))
    .option("database", "knowledge_db")
    .option("collection", "ontology_nodes")
    .option("aggregation.pipeline", json.dumps(pipeline))
    .option("aggregation.allowDiskUse", "true")
    .load()
)

# 4. Join directly with your existing Databricks Delta table
enriched_df = databricks_events_df.join(
    ontology_df,
    databricks_events_df.concept_id == ontology_df._id,
    "left"
)
```

---

## Step 4: Alternative — Targeted Key Lookups via PyMongo (Small Batch Subset)

If your Databricks job only needs ontology resolution for a small list of distinct IDs per run (e.g., a few thousand keys), avoid scanning the whole MongoDB collection by filtering with `$in` first using `pymongo`:

```python
from pymongo import MongoClient
from pyspark.sql.functions import broadcast

# 1. Collect distinct concept IDs from your Databricks DataFrame
keys = [
    row.concept_id
    for row in databricks_events_df.select("concept_id").distinct().collect()
    if row.concept_id is not None
]

# 2. Run targeted $match + $graphLookup directly on MongoDB
client = MongoClient(dbutils.secrets.get(scope="mongo", key="uri"))
collection = client["knowledge_db"]["ontology_nodes"]

pipeline = [
    {"$match": {"_id": {"$in": keys}}},
    {
        "$graphLookup": {
            "from": "ontology_nodes",
            "startWith": "$parent_id",
            "connectFromField": "parent_id",
            "connectToField": "_id",
            "as": "ancestors",
            "maxDepth": 5
        }
    },
    {
        "$project": {
            "_id": 1,
            "label": 1,
            "ancestors._id": 1,
            "ancestors.label": 1
        }
    }
]

results = list(collection.aggregate(pipeline, allowDiskUse=True))

# 3. Convert results to a small Spark DataFrame and broadcast-join
ontology_lookup_df = spark.createDataFrame(results)
enriched_df = databricks_events_df.join(
    broadcast(ontology_lookup_df),
    databricks_events_df.concept_id == ontology_lookup_df._id,
    "left"
)
```

---

## Step 5: Production Guardrails & Optimization Checklist

* **Cap Recursion Depth (`maxDepth`):** Always set `maxDepth` inside `$graphLookup` to prevent runaway queries or memory exhaustion on cyclic or unexpectedly deep hierarchies.
* **Enable `allowDiskUse`:** MongoDB enforces a 100 MB memory limit per aggregation stage. Keep `allowDiskUse` enabled for dense or large graph traversals.
* **Define an Explicit Spark Schema (If Nodes Vary):** Spark infers schema from the first 1,000 documents returned. If ontology nodes have irregular attributes across hierarchy levels, pass an explicit PySpark `StructType` using `.schema(custom_schema)` on `spark.read` to prevent schema drift or null-casting issues.
* **Keep `$project` Tight:** Strip out unused metadata arrays inside MongoDB before data crosses the network into Databricks executors.