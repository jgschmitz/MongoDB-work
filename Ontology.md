Step-by-Step Guide: Querying a MongoDB Ontology with $graphLookup from Databricks

This guide outlines how to keep an ontology dataset exclusively in MongoDB and execute recursive $graphLookup traversals directly on the MongoDB server from Databricks—avoiding full data duplication or ingestion into Delta Lake.

Step 1: Prepare the MongoDB Collection & Indexes

Before connecting Databricks, ensure the MongoDB ontology collection is indexed for recursive graph traversal.

Verify connectToField Index:

$graphLookup performs repeated lookups against connectToField on every recursive hop.

Ensure that field (e.g., _id or node_id) has an index in MongoDB:

db.ontology_nodes.createIndex({ "node_id": 1 })


Verify Filter Indexes (Optional):

If you plan to filter the starting nodes using a $match stage (e.g., by domain or version), index that field as well to avoid a collection scan at the start of the pipeline.

Step 2: Configure Network & Secret Access in Databricks

Allowlist Network Connectivity:

Ensure Databricks' NAT Gateway / outbound static IPs are allowlisted in MongoDB Atlas → Network Access (or configure VPC Peering / AWS PrivateLink / Azure Private Link between the Databricks VPC/VNet and MongoDB).

Store Connection URI Securely:

Store the MongoDB connection string (mongodb+srv://...) in a Databricks Secret Scope rather than hardcoding it in notebooks:

databricks secrets create-scope mongo
databricks secrets put-secret mongo uri


Step 3: Install the MongoDB Spark Connector on Databricks

In the Databricks workspace, go to Compute and select your target cluster.

Navigate to the Libraries tab → click Install New → select Maven.

Search for and install the official MongoDB Spark Connector (v10+) matching your cluster's Scala runtime version:

Example coordinate (Scala 2.12): org.mongodb.spark:mongo-spark-connector_2.12:10.4.0

Restart or start the cluster to load the library.

Step 4: Execute $graphLookup via Aggregation Pipeline Pushdown

Use the Spark Connector's .option("aggregation.pipeline", ...) to push the $graphLookup execution down to MongoDB. MongoDB will traverse the graph locally and return only the resolved DataFrame to Databricks.

Option A: Standard Spark Read with Pipeline Pushdown (Full or Filtered Ontology)

Use this approach when joining a Databricks Delta table against a broad ontology or domain subset.

import json

# 1. Define the recursive ontology traversal to execute inside MongoDB
pipeline = [
    # Optional: filter down to only relevant ontology nodes before traversing
    {"$match": {"domain": "supply_chain"}},
    {
        "$graphLookup": {
            "from": "ontology_nodes",          # Target collection in MongoDB
            "startWith": "$parent_id",         # Field to start traversal from
            "connectFromField": "parent_id",   # Recursive outgoing link
            "connectToField": "_id",           # Indexed target field to match against
            "as": "ancestors",                 # Output array of traversed nodes
            "maxDepth": 5,                     # Guardrail against deep/cyclic graphs
            "depthField": "hierarchy_level"    # Optional: tracks hop distance
        }
    },
    # Project only the fields Spark needs to minimize network transfer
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

# 2. Read from MongoDB with pipeline pushdown (no full collection copy)
ontology_df = (
    spark.read.format("mongodb")
    .option("connection.uri", dbutils.secrets.get(scope="mongo", key="uri"))
    .option("database", "knowledge_db")
    .option("collection", "ontology_nodes")
    .option("aggregation.pipeline", json.dumps(pipeline))
    .option("aggregation.allowDiskUse", "true")  # Prevents 100MB stage memory errors
    .load()
)

# 3. Join directly with your existing Databricks Delta table
enriched_df = databricks_events_df.join(
    ontology_df,
    databricks_events_df.concept_id == ontology_df._id,
    "left"
)


Option B: Targeted Key Lookup via PyMongo (Small Subset of Keys per Batch)

If your Databricks job only needs ontology resolution for a small list of distinct keys per run, querying only those keys avoids scanning unrelated ontology branches:

from pymongo import MongoClient

# 1. Collect distinct keys needed from the Databricks DataFrame
keys = [row.concept_id for row in databricks_events_df.select("concept_id").distinct().collect()]

# 2. Run a targeted $graphLookup directly via PyMongo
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
    {"$project": {"_id": 1, "label": 1, "ancestors._id": 1, "ancestors.label": 1}}
]

results = list(collection.aggregate(pipeline, allowDiskUse=True))

# 3. Convert results into a small Spark DataFrame and broadcast-join
ontology_subset_df = spark.createDataFrame(results)
enriched_df = databricks_events_df.join(
    ontology_subset_df,
    databricks_events_df.concept_id == ontology_subset_df._id,
    "left"
)


Step 5: Apply Production Guardrails & Schema Validation

Before promoting the job to production, apply these final checks:

Always Set maxDepth: Prevent infinite loops or excessive memory usage on cyclic or deeply nested ontology graphs by explicitly setting maxDepth inside $graphLookup.

Enable allowDiskUse: Dense graph traversals can easily exceed MongoDB's 100 MB in-memory aggregation stage limit. Keep .option("aggregation.allowDiskUse", "true") enabled.

Enforce an Explicit Spark Schema (If Node Fields Vary): By default, the MongoDB Spark Connector infers the DataFrame schema from the first 1,000 documents. If ontology nodes have irregular attributes across hierarchy levels, pass an explicit PySpark StructType via .schema(custom_schema) before .load() to prevent missing fields or type mismatches.
