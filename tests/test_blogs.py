import os
import datetime
from bson import ObjectId
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

# Mock environment variables before importing app components
os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DATABASE_NAME", "testdb")
os.environ.setdefault("JWT_SECRET_KEY", "test-secret")
os.environ.setdefault("RESEND_API_KEY", "test-resend")
os.environ.setdefault("STRIPE_SECRET_KEY", "test-stripe")
os.environ.setdefault("SES_FROM_EMAIL", "test@example.com")

from app.routes import blogs
from app.core.security import get_current_admin

# ─── Fake Database Collection ──────────────────────────────────────────────────
class FakeCollection:
    def __init__(self):
        self.docs = {}

    async def find_one(self, query):
        for doc in self.docs.values():
            match = True
            for k, v in query.items():
                if k == "_id":
                    if doc["_id"] != v:
                        match = False
                elif k == "slug":
                    if doc.get("slug") != v:
                        match = False
                elif isinstance(v, dict) and "$ne" in v:
                    if doc["_id"] == v["$ne"]:
                        match = False
                elif doc.get(k) != v:
                    match = False
            if match:
                return doc
        return None

    async def insert_one(self, doc):
        doc_id = ObjectId()
        doc["_id"] = doc_id
        self.docs[str(doc_id)] = doc
        class InsertResult:
            inserted_id = doc_id
        return InsertResult()

    def find(self, query=None):
        query = query or {}
        results = []
        for doc in self.docs.values():
            match = True
            for k, v in query.items():
                if k == "tags":
                    if v not in doc.get("tags", []):
                        match = False
                elif doc.get(k) != v:
                    match = False
            if match:
                results.append(doc)

        class FakeCursor:
            def __init__(self, items):
                # Sort newest first
                self.items = sorted(
                    items, 
                    key=lambda x: x.get("created_at", datetime.datetime.utcnow()), 
                    reverse=True
                )
                self.index = 0

            def sort(self, *args, **kwargs):
                return self

            def skip(self, n):
                self.items = self.items[n:]
                return self

            def limit(self, n):
                self.items = self.items[:n]
                return self

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self.index >= len(self.items):
                    raise StopAsyncIteration
                item = self.items[self.index]
                self.index += 1
                return item

        return FakeCursor(results)

    async def update_one(self, query, update):
        doc = await self.find_one(query)
        if doc and "$set" in update:
            doc.update(update["$set"])
        return None

    async def delete_one(self, query):
        doc = await self.find_one(query)
        if doc:
            self.docs.pop(str(doc["_id"]), None)
        return None


class FakeDB:
    def __init__(self):
        self.blogs = FakeCollection()


# ─── Tests ────────────────────────────────────────────────────────────────────

def test_create_blog(monkeypatch):
    fake_db = FakeDB()
    monkeypatch.setattr(blogs, "db", fake_db)

    app = FastAPI()
    app.include_router(blogs.router)
    
    # Override current admin dependency to return mock admin
    app.dependency_overrides[get_current_admin] = lambda: {"role": "admin"}
    client = TestClient(app)

    # 1. Create a blog successfully
    payload = {
        "title": "First Blog",
        "slug": "first-blog",
        "content": "This is content",
        "status": "draft"
    }
    response = client.post("/blogs/", json=payload)
    assert response.status_code == 200
    data = response.json()
    assert data["message"] == "Blog post created successfully"
    assert "blog_id" in data

    # 2. Try creating duplicate slug
    response = client.post("/blogs/", json=payload)
    assert response.status_code == 400
    assert "slug already exists" in response.json()["detail"]


def test_get_blogs_public_and_admin(monkeypatch):
    fake_db = FakeDB()
    monkeypatch.setattr(blogs, "db", fake_db)

    app = FastAPI()
    app.include_router(blogs.router)
    app.dependency_overrides[get_current_admin] = lambda: {"role": "admin"}
    client = TestClient(app)

    # Setup pre-existing draft and published blogs
    # Wait, we need to create blogs using client or mock database directly
    # Let's insert them directly into fake collection
    # Note: we need them to be in the database
    b1_id = ObjectId()
    fake_db.blogs.docs[str(b1_id)] = {
        "_id": b1_id,
        "title": "Published One",
        "slug": "pub-one",
        "content": "some text",
        "status": "published",
        "tags": ["tech"],
        "created_at": datetime.datetime.utcnow() - datetime.timedelta(days=1)
    }
    
    b2_id = ObjectId()
    fake_db.blogs.docs[str(b2_id)] = {
        "_id": b2_id,
        "title": "Draft One",
        "slug": "draft-one",
        "content": "draft text",
        "status": "draft",
        "tags": ["personal"],
        "created_at": datetime.datetime.utcnow()
    }

    # 1. Public GET blogs list should only return published blogs
    response = client.get("/blogs/")
    assert response.status_code == 200
    data = response.json()
    assert len(data) == 1
    assert data[0]["slug"] == "pub-one"

    # 2. Admin GET blogs list should return all blogs (drafts + published)
    response = client.get("/blogs/admin")
    assert response.status_code == 200
    admin_data = response.json()
    assert len(admin_data) == 2
    # Sorted newest first (draft-one is newer)
    assert admin_data[0]["slug"] == "draft-one"
    assert admin_data[1]["slug"] == "pub-one"


def test_get_single_blog(monkeypatch):
    fake_db = FakeDB()
    monkeypatch.setattr(blogs, "db", fake_db)

    app = FastAPI()
    app.include_router(blogs.router)
    client = TestClient(app)

    pub_id = ObjectId()
    draft_id = ObjectId()

    fake_db.blogs.docs[str(pub_id)] = {
        "_id": pub_id,
        "title": "Published",
        "slug": "pub-blog",
        "content": "pub text",
        "status": "published"
    }

    fake_db.blogs.docs[str(draft_id)] = {
        "_id": draft_id,
        "title": "Draft",
        "slug": "draft-blog",
        "content": "draft text",
        "status": "draft"
    }

    # 1. Public can read published blog by ID or slug
    response = client.get(f"/blogs/{str(pub_id)}")
    assert response.status_code == 200
    assert response.json()["slug"] == "pub-blog"

    response = client.get("/blogs/pub-blog")
    assert response.status_code == 200

    # 2. Public CANNOT read draft blog (returns 404)
    monkeypatch.setattr(blogs, "_is_admin", lambda request: False)
    response = client.get(f"/blogs/{str(draft_id)}")
    assert response.status_code == 404

    response = client.get("/blogs/draft-blog")
    assert response.status_code == 404

    # 3. Admin CAN read draft blog
    monkeypatch.setattr(blogs, "_is_admin", lambda request: True)
    response = client.get(f"/blogs/{str(draft_id)}")
    assert response.status_code == 200
    assert response.json()["slug"] == "draft-blog"


def test_update_blog(monkeypatch):
    fake_db = FakeDB()
    monkeypatch.setattr(blogs, "db", fake_db)

    app = FastAPI()
    app.include_router(blogs.router)
    app.dependency_overrides[get_current_admin] = lambda: {"role": "admin"}
    client = TestClient(app)

    b_id = ObjectId()
    fake_db.blogs.docs[str(b_id)] = {
        "_id": b_id,
        "title": "Old Title",
        "slug": "old-slug",
        "content": "old content",
        "status": "draft"
    }

    other_id = ObjectId()
    fake_db.blogs.docs[str(other_id)] = {
        "_id": other_id,
        "title": "Other Title",
        "slug": "other-slug",
        "content": "other content",
        "status": "draft"
    }

    # 1. Update title and content successfully
    response = client.put(f"/blogs/{str(b_id)}", json={"title": "New Title", "content": "New Content"})
    assert response.status_code == 200
    assert fake_db.blogs.docs[str(b_id)]["title"] == "New Title"
    assert fake_db.blogs.docs[str(b_id)]["content"] == "New Content"

    # 2. Try updating to a duplicate slug
    response = client.put(f"/blogs/{str(b_id)}", json={"slug": "other-slug"})
    assert response.status_code == 400
    assert "slug already exists" in response.json()["detail"]

    # 3. Update slug successfully
    response = client.put(f"/blogs/{str(b_id)}", json={"slug": "unique-slug"})
    assert response.status_code == 200
    assert fake_db.blogs.docs[str(b_id)]["slug"] == "unique-slug"


def test_delete_blog(monkeypatch):
    fake_db = FakeDB()
    monkeypatch.setattr(blogs, "db", fake_db)

    app = FastAPI()
    app.include_router(blogs.router)
    app.dependency_overrides[get_current_admin] = lambda: {"role": "admin"}
    client = TestClient(app)

    b_id = ObjectId()
    fake_db.blogs.docs[str(b_id)] = {
        "_id": b_id,
        "title": "To Delete",
        "slug": "to-delete",
        "content": "content",
        "status": "draft"
    }

    # 1. Delete successfully
    response = client.delete(f"/blogs/{str(b_id)}")
    assert response.status_code == 200
    assert str(b_id) not in fake_db.blogs.docs

    # 2. Delete non-existent ID
    response = client.delete(f"/blogs/{str(ObjectId())}")
    assert response.status_code == 404
