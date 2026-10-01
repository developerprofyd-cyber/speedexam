import os

os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DATABASE_NAME", "testdb")
os.environ.setdefault("JWT_SECRET_KEY", "test-secret")
os.environ.setdefault("RESEND_API_KEY", "test-resend")
os.environ.setdefault("STRIPE_SECRET_KEY", "test-stripe")
os.environ.setdefault("SES_FROM_EMAIL", "test@example.com")

from app.routes import quizzes


def test_process_question_images_never_reads_server_files(tmp_path, monkeypatch):
    # A file-name value must never be read from disk and published — that
    # let a quiz author exfiltrate e.g. .env through the public CDN.
    (tmp_path / ".env").write_text("JWT_SECRET_KEY=top-secret")
    monkeypatch.chdir(tmp_path)

    uploads = []
    monkeypatch.setattr(quizzes, "upload_file_to_storage", lambda *a, **k: uploads.append(a) or "x")

    quiz_data = {"questions": [{"id": "q", "image_url": ".env"}]}
    quizzes._process_question_images(quiz_data)

    assert uploads == []
    assert quiz_data["questions"][0]["image_url"] == ".env"


def test_process_question_images_rejects_non_image_data_url(monkeypatch):
    import pytest
    from fastapi import HTTPException

    monkeypatch.setattr(quizzes, "upload_file_to_storage", lambda *a, **k: "x")
    quiz_data = {"questions": [{"id": "q", "image_url": "data:text/html;base64,PGgxPmhpPC9oMT4="}]}
    with pytest.raises(HTTPException):
        quizzes._process_question_images(quiz_data)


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
