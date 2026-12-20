"""Train shell identity from independent labels with run/patch holdouts.

Use --manifest labels.json --dry-run to inspect the split without loading PyTorch.
The existing unverified image folders cannot establish held-out accuracy.
"""

from __future__ import annotations

import argparse
from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile

from PIL import Image

from .evaluation import grouped_split, load_labels, score_predictions

SCRIPT_DIR = Path(__file__).resolve().parent
DATA_DIR = SCRIPT_DIR / "training_data" / "shells"
MODEL_DIR = SCRIPT_DIR / "models"
MODEL_PATH = MODEL_DIR / "shell_classifier.pth"
CLASSES_PATH = MODEL_DIR / "shell_classes.json"
IMG_SIZE = 224
BATCH_SIZE = 8
NUM_EPOCHS = 80
LEARNING_RATE = 1e-3
LR_BACKBONE = 1e-5
WEIGHT_DECAY = 1e-4
UNFREEZE_BACKBONE_EPOCH = 20


class ShellDataset:
    """Map-style dataset containing only the explicitly assigned split."""

    def __init__(self, records, class_names, transform=None):
        self.classes = list(class_names)
        self.class_to_idx = {name: index for index, name in enumerate(self.classes)}
        self.samples = [(record.image, self.class_to_idx[record.labels["shell_name"]]) for record in records]
        self.transform = transform

    def __len__(self):
        return len(self.samples)

    def __getitem__(self, index):
        path, label = self.samples[index]
        with Image.open(path) as image:
            image = image.convert("RGB")
            if self.transform:
                image = self.transform(image)
        return image, label


def build_transforms():
    from torchvision import transforms
    train_transform = transforms.Compose([
        transforms.Resize((IMG_SIZE + 32, IMG_SIZE + 32)),
        transforms.RandomCrop(IMG_SIZE),
        transforms.RandomHorizontalFlip(p=0.5),
        transforms.RandomRotation(15),
        transforms.ColorJitter(brightness=0.3, contrast=0.3, saturation=0.3, hue=0.1),
        transforms.RandomAffine(degrees=0, translate=(0.1, 0.1), scale=(0.85, 1.15)),
        transforms.RandomGrayscale(p=0.05),
        transforms.GaussianBlur(kernel_size=3, sigma=(0.1, 1.0)),
        transforms.ToTensor(),
        transforms.Normalize(mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]),
        transforms.RandomErasing(p=0.2, scale=(0.02, 0.15)),
    ])

    eval_transform = transforms.Compose([
        transforms.Resize((IMG_SIZE, IMG_SIZE)),
        transforms.ToTensor(),
        transforms.Normalize(mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]),
    ])
    return train_transform, eval_transform


def build_model(num_classes):
    from torchvision import models
    from torch import nn

    model = models.mobilenet_v2(weights=models.MobileNet_V2_Weights.IMAGENET1K_V1)
    for parameter in model.features.parameters():
        parameter.requires_grad = False
    in_features = model.classifier[1].in_features
    model.classifier = nn.Sequential(nn.Dropout(p=0.3), nn.Linear(in_features, 256),
                                     nn.ReLU(), nn.Dropout(p=0.2), nn.Linear(256, num_classes))
    return model


def evaluate_classifier(model, loader, records, class_names, device, threshold=0.8):
    import torch

    model.eval()
    predictions = []
    top_one_correct = 0
    offset = 0
    with torch.inference_mode():
        for images, labels in loader:
            probabilities = torch.softmax(model(images.to(device)), dim=1)
            confidence, predicted = probabilities.max(1)
            for index in range(len(labels)):
                top_one_correct += int(predicted[index].item() == labels[index].item())
                name = class_names[predicted[index].item()] if confidence[index].item() >= threshold else None
                predictions.append((records[offset], {"shell_name": name}))
                offset += 1
    metrics = score_predictions(predictions)
    metrics["top_one_accuracy"] = top_one_correct / len(records) if records else None
    metrics["acceptance_threshold"] = threshold
    metrics["by_class"] = {name: score_predictions([(record, result) for record, result in predictions
                                                   if record.labels["shell_name"] == name])
                           for name in class_names}
    return metrics


def training_plan(manifest_path, *, holdout_patch=None, seed=0):
    records = load_labels(manifest_path)
    if not records or any(not isinstance(record.labels.get("shell_name"), str)
                          or not record.labels["shell_name"].strip() for record in records):
        raise ValueError("Training needs independent shell_name labels for every image")
    records = [replace(record, labels={"shell_name": record.labels["shell_name"].strip().casefold()})
               for record in records]
    splits = grouped_split(records, holdout_patch=holdout_patch, seed=seed)
    if not splits["train"]:
        raise ValueError("The split has no training examples")
    classes = sorted({record.labels["shell_name"] for record in splits["train"]})
    summary = {name: {"images": len(images), "runs": sorted({item.run_id for item in images}),
                      "patches": sorted({item.patch_id for item in images}),
                      "image_hashes": [item.sha256 for item in images]}
               for name, images in splits.items()}
    return splits, classes, summary


def _save_checkpoint(torch, checkpoint, class_names):
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    weight_fd, weight_path = tempfile.mkstemp(dir=MODEL_DIR, suffix=".pth.tmp")
    classes_fd, classes_path = tempfile.mkstemp(dir=MODEL_DIR, suffix=".json.tmp")
    os.close(weight_fd)
    try:
        with os.fdopen(classes_fd, "w", encoding="utf-8") as stream:
            json.dump({str(index): name for index, name in enumerate(class_names)}, stream, indent=2)
        torch.save(checkpoint, weight_path)
        os.replace(weight_path, MODEL_PATH)
        os.replace(classes_path, CLASSES_PATH)
    finally:
        Path(weight_path).unlink(missing_ok=True)
        Path(classes_path).unlink(missing_ok=True)


def train(manifest_path=None, *, holdout_patch=None, seed=0, dry_run=False):
    if manifest_path is None:
        return {"status": "needs_labels", "message":
                "Supply --manifest with independently reviewed shell labels, run IDs, and patch IDs. "
                "Existing database-derived folders are unverified drafts."}
    splits, class_names, summary = training_plan(manifest_path, holdout_patch=holdout_patch, seed=seed)
    report = {"status": "ready", "classes": class_names, "splits": summary,
              "heldout_patch": holdout_patch, "seed": seed}
    if dry_run:
        return report

    # Training dependencies load only after independent labels and splits pass validation.
    import torch
    from torch import nn, optim
    from torch.utils.data import DataLoader, WeightedRandomSampler

    torch.manual_seed(seed)
    train_transform, eval_transform = build_transforms()
    dataset = ShellDataset(splits["train"], class_names, transform=train_transform)
    validation = ShellDataset(splits["validation"], class_names, transform=eval_transform)
    test = ShellDataset(splits["test"], class_names, transform=eval_transform)
    counts = [sum(label == index for _, label in dataset.samples) for index in range(len(class_names))]
    weights = torch.tensor([1.0 / counts[label] for _, label in dataset.samples], dtype=torch.float64)
    sampler = WeightedRandomSampler(weights, num_samples=max(counts) * len(class_names), replacement=True)
    loader = DataLoader(dataset, batch_size=BATCH_SIZE, sampler=sampler, num_workers=0)
    validation_loader = DataLoader(validation, batch_size=BATCH_SIZE, shuffle=False, num_workers=0)
    test_loader = DataLoader(test, batch_size=BATCH_SIZE, shuffle=False, num_workers=0)
    model = build_model(len(class_names))
    device = torch.device("cpu")
    model.to(device)
    # The sampler already balances class frequency. Applying inverse-frequency loss again
    # would give the rare classes a second, unintended multiplier.
    criterion = nn.CrossEntropyLoss()
    optimizer = optim.Adam(model.classifier.parameters(), lr=LEARNING_RATE, weight_decay=WEIGHT_DECAY)
    scheduler = optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=NUM_EPOCHS, eta_min=1e-6)
    best_state = None
    best_accuracy = -1.0
    validation_metrics = None
    for epoch in range(1, NUM_EPOCHS + 1):
        if epoch == UNFREEZE_BACKBONE_EPOCH:
            for parameter in model.features.parameters():
                parameter.requires_grad = True
            optimizer.add_param_group({"params": model.features.parameters(), "lr": LR_BACKBONE})
        model.train()
        correct, total = 0, 0
        for images, labels in loader:
            images, labels = images.to(device), labels.to(device)
            optimizer.zero_grad()
            outputs = model(images)
            criterion(outputs, labels).backward()
            optimizer.step()
            correct += outputs.argmax(1).eq(labels).sum().item()
            total += len(labels)
        scheduler.step()
        if splits["validation"]:
            metrics = evaluate_classifier(model, validation_loader, splits["validation"], class_names, device)
            if metrics["top_one_accuracy"] > best_accuracy:
                best_accuracy = metrics["top_one_accuracy"]
                validation_metrics = metrics
                best_state = {key: value.detach().cpu().clone() for key, value in model.state_dict().items()}
        if epoch <= 5 or epoch % 10 == 0:
            print(f"Epoch {epoch}/{NUM_EPOCHS} training_accuracy={correct / total:.3f}")
    if best_state is not None:
        model.load_state_dict(best_state)
    # The test split is measured once, after choosing the checkpoint using validation only.
    test_metrics = evaluate_classifier(model, test_loader, splits["test"], class_names, device)
    report.update(status="trained", validation=validation_metrics, test=test_metrics)
    checkpoint = {"model_state_dict": model.state_dict(), "num_classes": len(class_names),
                  "class_names": class_names, "training_provenance": report}
    _save_checkpoint(torch, checkpoint, class_names)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, help="Independent per-image label manifest")
    parser.add_argument("--holdout-patch", help="Game patch reserved entirely for the final test")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--dry-run", action="store_true", help="Inspect labels and splits without importing PyTorch")
    args = parser.parse_args()
    print(json.dumps(train(args.manifest, holdout_patch=args.holdout_patch, seed=args.seed,
                           dry_run=args.dry_run), indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
