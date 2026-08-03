import os

os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DATABASE_NAME", "testdb")
os.environ.setdefault("JWT_SECRET_KEY", "test-secret")
os.environ.setdefault("RESEND_API_KEY", "test-resend")
os.environ.setdefault("STRIPE_SECRET_KEY", "test-stripe")
os.environ.setdefault("SES_FROM_EMAIL", "test@example.com")

from app.routes import quizzes


def test_process_question_images_uploads_local_filename(tmp_path, monkeypatch):
    image_file = tmp_path / "question-1.jpg"
    image_file.write_bytes(b"fake-image-bytes")

    captured = {}

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        quizzes,
        "upload_file_to_storage",
        lambda file_bytes, filename, content_type: captured.setdefault("url", f"https://cdn.example.com/{filename}"),
    )

    quiz_data = {
        "questions": [
            {
                "id": "question-1",
                "image_url": "question-1.jpg",
            }
        ]
    }

    quizzes._process_question_images(quiz_data)

    assert captured["url"].startswith("https://cdn.example.com/")
    assert quiz_data["questions"][0]["image_url"] == captured["url"]


def test_process_question_images_preserves_plain_filename_without_file(monkeypatch):
    quiz_data = {
        "questions": [
            {
                "id": "question-2",
                "image_url": "question-1.jpg",
            }
        ]
    }

    monkeypatch.setattr(
        quizzes,
        "upload_file_to_storage",
        lambda *args, **kwargs: "https://cdn.example.com/question-1.jpg",
    )

    quizzes._process_question_images(quiz_data)

    assert quiz_data["questions"][0]["image_url"] == "question-1.jpg"
