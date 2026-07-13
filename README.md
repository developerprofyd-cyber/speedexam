# Backend Changes

## Fill In The Blank Questions

The quiz create API now supports two question types:

- `mcq`
- `fill_blank`

Previously, every question was treated as an MCQ and required exactly four options. Now, the backend accepts fill-in-the-blank questions without options.

## Files Changed

### `app/models/quiz.py`

Updated `QuestionCreate`.

Added fields:

```json
{
  "question_type": "mcq",
  "acceptable_answers": [],
  "case_sensitive": false
}
```

Behavior:

- `question_type` defaults to `mcq`.
- MCQ questions still require exactly four options.
- MCQ `correct_answer` must be one of `"0"`, `"1"`, `"2"`, or `"3"`.
- Fill-in-the-blank questions do not require options.
- Fill-in-the-blank `correct_answer` stores the expected text answer.
- `acceptable_answers` can store alternate valid answers.
- `case_sensitive` controls whether text matching should care about uppercase/lowercase.

### `app/services/scoring.py`

Updated score calculation logic.

Behavior:

- MCQ answers are checked by comparing selected option index with `correct_answer`.
- Fill-in-the-blank answers are checked by comparing submitted text with `correct_answer` or `acceptable_answers`.
- Fill-in-the-blank matching trims extra spaces.
- Fill-in-the-blank matching is case-insensitive by default.

Example:

```text
" Paris "
```

will match:

```text
paris
```

when `case_sensitive` is `false`.

### `app/routes/student.py`

Updated result counting logic.

The student result helper now uses the same answer-checking function from `scoring.py`, so correct/wrong counts also support fill-in-the-blank questions.

## Example MCQ Question

```json
{
  "question_type": "mcq",
  "text": "What is 2 + 2?",
  "options": ["1", "2", "3", "4"],
  "correct_answer": "3",
  "marks": 1
}
```

Because `question_type` defaults to `mcq`, old payloads like this still work:

```json
{
  "text": "What is 2 + 2?",
  "options": ["1", "2", "3", "4"],
  "correct_answer": "3",
  "marks": 1
}
```

## Example Fill In The Blank Question

```json
{
  "question_type": "fill_blank",
  "text": "The capital of France is ____.",
  "correct_answer": "Paris",
  "acceptable_answers": ["Paris", "paris"],
  "case_sensitive": false,
  "marks": 1
}
```

For fill-in-the-blank questions, the frontend should still submit the student's answer in the existing `selected_option` field:

```json
{
  "question_id": "question-id-here",
  "selected_option": "Paris"
}
```

## Full Quiz Create Example

```json
{
  "title": "General Knowledge Quiz",
  "description": "Quiz with MCQ and fill in the blank questions",
  "year_group": "Year 5",
  "access_type": "Student Login Portal",
  "access_opens": null,
  "access_closes": null,
  "timer_mode": "overall",
  "timer_value": "30",
  "questions": [
    {
      "question_type": "mcq",
      "text": "What is 2 + 2?",
      "options": ["1", "2", "3", "4"],
      "correct_answer": "3",
      "marks": 1
    },
    {
      "question_type": "fill_blank",
      "text": "The capital of France is ____.",
      "correct_answer": "Paris",
      "acceptable_answers": ["Paris"],
      "case_sensitive": false,
      "marks": 1
    }
  ],
  "settings": {
    "allowBack": false,
    "allowSkip": true,
    "allowEdit": true,
    "allowEarlySubmit": true,
    "showCalculator": false,
    "showQuestionPanel": true,
    "showProgressBar": true,
    "autoSubmitOnTime": true,
    "fullscreenEnforce": true,
    "disableRightClick": true,
    "disableCopyPaste": true,
    "tabSwitchWarning": true,
    "playBackgroundMusic": true,
    "playCorrectSound": true,
    "playWrongSound": true,
    "playCountdownAlert": false,
    "violation_limit": 5
  }
}
```

## Validation Notes

- If `question_type` is `mcq`, `options` is required and must contain exactly four items.
- If `question_type` is `fill_blank`, `options` is automatically saved as an empty list.
- If `question_type` is `fill_blank`, `correct_answer` must not be empty.
- Existing MCQ quiz creation requests remain compatible.

## Student Quiz Session APIs

Use the `quiz-attempts` endpoints when the frontend needs to save student progress and resume an unfinished quiz session.

### Session Flow

1. Start the quiz attempt when the student opens the quiz.
2. Save progress whenever the student answers, moves between questions, or every few seconds.
3. Resume the active attempt if the student refreshes the browser or returns later.
4. Submit the attempt when the student finishes the quiz.

### Start Or Resume Existing Attempt

```http
POST /quiz-attempts/start
```

Request:

```json
{
  "quiz_id": "QUIZ_ID",
  "student_id": "STUDENT_ID"
}
```

Behavior:

- Checks that the quiz exists.
- Blocks the student if they already submitted this quiz.
- Returns the existing in-progress attempt if one already exists.
- Creates a new attempt if there is no active attempt.
- Returns both `attempt` and `quiz`, so the frontend can render the quiz and store the attempt id.

Important response fields:

```json
{
  "attempt": {
    "_id": "ATTEMPT_ID",
    "quiz_id": "QUIZ_ID",
    "student_id": "STUDENT_ID",
    "status": "in_progress",
    "answers": [],
    "current_question_id": null,
    "current_question_index": 0,
    "time_spent": 0,
    "remaining_time": null,
    "warnings": 0
  },
  "quiz": {}
}
```

The frontend should store `attempt._id` in state or local storage.

### Save Student Progress

```http
PATCH /quiz-attempts/{attempt_id}/progress
```

Request:

```json
{
  "answers": [
    {
      "question_id": "QUESTION_ID_1",
      "selected_option": "2"
    },
    {
      "question_id": "QUESTION_ID_2",
      "answer_text": "Paris"
    }
  ],
  "current_question_id": "QUESTION_ID_2",
  "current_question_index": 1,
  "time_spent": 95,
  "remaining_time": 505,
  "warnings": 1
}
```

Behavior:

- Updates the saved answers.
- Updates the current question position.
- Updates timer values and warning count.
- Updates `last_activity_at`.
- Rejects updates for attempts that are no longer `in_progress`.

Answer format:

- For MCQ, send `selected_option` as the selected option index string.
- For fill-in-the-blank, send `selected_option`, `answer`, or `answer_text`.
- The backend stores all answer values as `selected_option`.

### Resume Active Attempt

```http
GET /quiz-attempts/resume/{quiz_id}/{student_id}
```

Behavior:

- Returns the active `in_progress` attempt for this student and quiz.
- Returns the quiz data with the attempt.
- Returns `404` if there is no active attempt.

Use the response to restore frontend state:

```json
{
  "answers": [],
  "current_question_id": "QUESTION_ID",
  "current_question_index": 2,
  "time_spent": 120,
  "remaining_time": 480,
  "warnings": 0
}
```

### Submit Attempt

```http
POST /quiz-attempts/{attempt_id}/submit
```

Request body is not required.

Behavior:

- Loads the saved attempt answers.
- Calculates score and percentage.
- Creates a final record in `submissions`.
- Marks the attempt as `submitted`.
- Updates rankings for the quiz.
- Blocks duplicate submissions for the same student and quiz.

Response:

```json
{
  "message": "Quiz submitted successfully",
  "submission_id": "SUBMISSION_ID",
  "score": 8,
  "percentage": 80
}
```

### Direct Submit API

```http
POST /submissions/submit
```

This endpoint directly creates a final submission from the request body. It is useful when the frontend does not need resumable quiz sessions.

Request:

```json
{
  "quiz_id": "QUIZ_ID",
  "student_id": "STUDENT_ID",
  "answers": [
    {
      "question_id": "QUESTION_ID",
      "selected_option": "2"
    }
  ],
  "time_taken": 120,
  "warnings": 0
}
```

For resumable student sessions, prefer the `/quiz-attempts` flow instead of direct submit.

## Verification

The schema was checked locally with:

- one old-style MCQ question
- one new fill-in-the-blank question

Both payload styles passed validation.
