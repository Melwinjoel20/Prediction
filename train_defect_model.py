import pandas as pd
import joblib
import json
import time
import numpy as np
import os

from sklearn.model_selection import train_test_split, learning_curve
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.ensemble import RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from xgboost import XGBClassifier
from sklearn.metrics import (
    accuracy_score,
    precision_score,
    recall_score,
    f1_score,
    roc_auc_score,
    confusion_matrix
)

# =========================
# 0. CREATE MODELS FOLDER
# =========================
MODEL_DIR = "models"
os.makedirs(MODEL_DIR, exist_ok=True)

# =========================
# 1. LOAD DATASET
# =========================
df = pd.read_csv("software_defect_prediction_dataset_cleaned.csv")

print("Dataset shape:", df.shape)
print("Columns:", df.columns.tolist())

# =========================
# 2. REMOVE UNWANTED FEATURES
# =========================
columns_to_remove = [
    "developer_experience_years",
    "num_developers",
    "commit_frequency",
    "bug_fix_commits",
    "past_defects",
    "build_failures"
]

df = df.drop(columns=columns_to_remove, errors="ignore")

print("\nColumns after cleaning:")
print(df.columns.tolist())

# =========================
# 3. DEFINE TARGET + FEATURES
# =========================
TARGET = "defect"

FEATURES = [
    "lines_of_code",
    "cyclomatic_complexity",
    "num_functions",
    "num_classes",
    "comment_density",
    "code_churn",
    "test_coverage",
    "duplication_percentage",
    "avg_function_length",
    "depth_of_inheritance",
    "response_for_class",
    "coupling_between_objects",
    "lack_of_cohesion",
    "static_analysis_warnings",
    "security_vulnerabilities",
    "performance_issues"
]

# =========================
# 4. HANDLE MISSING VALUES
# =========================
print("\nMissing values before cleaning:")
print(df[FEATURES + [TARGET]].isnull().sum())

df = df.dropna()

print("\nDataset shape after cleaning:", df.shape)
print("\nClass distribution:")
print(df[TARGET].value_counts())

# =========================
# 5. SPLIT DATA
# =========================
X = df[FEATURES]
y = df[TARGET]

X_train, X_test, y_train, y_test = train_test_split(
    X, y,
    test_size=0.2,
    random_state=42,
    stratify=y
)

print("\nTrain shape:", X_train.shape)
print("Test shape:", X_test.shape)

# =========================
# 6. DEFINE MODELS
# =========================
models = {
    "logistic_regression": Pipeline([
        ("scaler", StandardScaler()),
        ("model", LogisticRegression(max_iter=3000, class_weight="balanced"))
    ]),
    "random_forest": RandomForestClassifier(
        n_estimators=300,
        max_depth=12,
        min_samples_split=5,
        min_samples_leaf=2,
        class_weight="balanced",
        random_state=42,
        n_jobs=-1
    ),
    "xgboost": XGBClassifier(
        n_estimators=300,
        max_depth=6,
        learning_rate=0.05,
        subsample=0.85,
        colsample_bytree=0.85,
        eval_metric="logloss",
        random_state=42,
        n_jobs=-1
    )
}

results = {}
best_model = None
best_f1 = -1

# =========================
# 7. TRAIN + EVALUATE
# =========================
for name, model in models.items():
    print(f"\nTraining {name}...")

    start_train = time.time()
    model.fit(X_train, y_train)
    train_time = round(time.time() - start_train, 4)

    start_pred = time.time()
    y_pred = model.predict(X_test)
    pred_time = time.time() - start_pred

    if hasattr(model, "predict_proba"):
        y_prob = model.predict_proba(X_test)[:, 1]
    else:
        y_prob = y_pred

    accuracy = round(accuracy_score(y_test, y_pred) * 100, 2)
    precision = round(precision_score(y_test, y_pred, zero_division=0) * 100, 2)
    recall = round(recall_score(y_test, y_pred, zero_division=0) * 100, 2)
    f1 = round(f1_score(y_test, y_pred, zero_division=0) * 100, 2)
    roc_auc = round(roc_auc_score(y_test, y_prob) * 100, 2)

    latency_ms = round((pred_time / len(X_test)) * 1000, 4)
    throughput_rps = round(len(X_test) / pred_time, 2)

    tn, fp, fn, tp = confusion_matrix(y_test, y_pred).ravel()

    results[name] = {
        "accuracy": accuracy,
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "roc_auc": roc_auc,
        "latency_ms": latency_ms,
        "throughput_rps": throughput_rps,
        "train_time_sec": train_time,
        "false_positives": int(fp),
        "false_negatives": int(fn),
        "true_positives": int(tp),
        "true_negatives": int(tn)
    }

    # ✅ SAVE MODEL (FIXED)
    model_path = os.path.join(MODEL_DIR, f"{name}.pkl")
    joblib.dump(model, model_path)

    if f1 > best_f1:
        best_f1 = f1
        best_model = name

# =========================
# 8. SAVE FEATURE NAMES
# =========================
joblib.dump(FEATURES, os.path.join(MODEL_DIR, "feature_names.pkl"))

# =========================
# 9. SAVE METRICS
# =========================
with open(os.path.join(MODEL_DIR, "metrics.json"), "w") as f:
    json.dump(results, f, indent=4)

# =========================
# 10. LEARNING CURVE
# =========================
print("\nGenerating learning curve...")

train_sizes, train_scores, test_scores = learning_curve(
    models["xgboost"],
    X,
    y,
    cv=5,
    scoring="f1",
    train_sizes=np.linspace(0.2, 1.0, 5),
    n_jobs=-1
)

learning_curve_data = {
    "train_sizes": train_sizes.tolist(),
    "train_f1_mean": np.mean(train_scores, axis=1).round(4).tolist(),
    "val_f1_mean": np.mean(test_scores, axis=1).round(4).tolist()
}

with open(os.path.join(MODEL_DIR, "learning_curve.json"), "w") as f:
    json.dump(learning_curve_data, f, indent=4)

# =========================
# 11. FINAL OUTPUT
# =========================
print("\n✅ Training complete!\n")

for model_name, metrics in results.items():
    print(f"--- {model_name.upper()} ---")
    for k, v in metrics.items():
        print(f"{k}: {v}")
    print()

print(f"🏆 Best model: {best_model} (F1 = {best_f1}%)")