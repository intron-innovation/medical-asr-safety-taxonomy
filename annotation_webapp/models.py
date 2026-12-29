"""Database models for ASR Annotation Tool."""
from datetime import datetime
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.dialects.postgresql import JSON

db = SQLAlchemy()


class Annotator(db.Model):
    """Pre-registered annotators."""
    __tablename__ = 'annotators'
    
    id = db.Column(db.Integer, primary_key=True)
    annotator_id = db.Column(db.String(50), unique=True, nullable=False, index=True)
    name = db.Column(db.String(200), nullable=False)
    email = db.Column(db.String(200), unique=True, nullable=False, index=True)
    affiliation = db.Column(db.String(200))
    is_admin = db.Column(db.Boolean, default=False, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    
    # Relationships
    annotations = db.relationship('Annotation', backref='annotator', lazy='dynamic')
    progress = db.relationship('AnnotationProgress', backref='annotator', uselist=False)
    
    def to_dict(self):
        return {
            'annotatorId': self.annotator_id,
            'name': self.name,
            'email': self.email,
            'affiliation': self.affiliation,
            'isAdmin': self.is_admin,
            'isActive': self.is_active
        }


class AnnotationData(db.Model):
    """Utterances to be annotated."""
    __tablename__ = 'annotation_data'
    
    id = db.Column(db.Integer, primary_key=True)
    utterance_id = db.Column(db.String(200), nullable=False, index=True)
    model_name = db.Column(db.String(50), nullable=False, index=True)  # whisper, phi4, etc.
    human_transcript = db.Column(db.Text, nullable=False)
    asr_transcript = db.Column(db.Text, nullable=False)
    asr_reconstructed = db.Column(db.Text, nullable=False)
    extra_data = db.Column(JSON)  # Store additional fields
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    
    # Composite unique constraint: same utterance can exist for different models
    __table_args__ = (
        db.UniqueConstraint('utterance_id', 'model_name', name='uix_utterance_model'),
    )
    
    def to_dict(self):
        return {
            'utterance_id': self.utterance_id,
            'model_name': self.model_name,
            'human_transcript': self.human_transcript,
            'asr_transcript': self.asr_transcript,
            'asr_reconstructed': self.asr_reconstructed,
            'audio_file': (self.extra_data or {}).get('audio_file', ''),
            'metadata': self.extra_data or {}
        }


class Annotation(db.Model):
    """Individual error annotations."""
    __tablename__ = 'annotations'
    
    id = db.Column(db.Integer, primary_key=True)
    error_id = db.Column(db.String(36), nullable=False, index=True)  # UUID: unique ID for each error occurrence
    annotator_id = db.Column(db.String(50), db.ForeignKey('annotators.annotator_id'), nullable=False, index=True)
    model_name = db.Column(db.String(50), nullable=False, index=True)  # whisper, phi4, etc.
    utterance_id = db.Column(db.String(200), nullable=False, index=True)
    error_type = db.Column(db.String(10), nullable=False)  # DEL, SUB, INS
    error_match = db.Column(db.String(500), nullable=False)
    taxonomy = db.Column(JSON, nullable=False)  # List of clinical taxonomy categories
    error_class = db.Column(JSON)  # List of ASR error class categories (stop_words, suffix_error, etc.)
    severity = db.Column(db.Integer, nullable=False)  # 0-5
    timestamp = db.Column(db.DateTime, default=datetime.utcnow)
    
    # Context information
    utterance_index = db.Column(db.Integer)
    human_transcript = db.Column(db.Text)
    asr_transcript = db.Column(db.Text)
    asr_reconstructed = db.Column(db.Text)
    human_transcript_ner = db.Column(db.Text)

    # Span location + provenance (manual selections store char offsets; source='manual')
    start_idx = db.Column(db.Integer)
    end_idx = db.Column(db.Integer)
    source = db.Column(db.String(10), default='auto')  # 'auto' | 'manual'
    
    # Unique constraint: one annotation per error instance per annotator
    # error_id allows multiple occurrences of the same word to be annotated separately
    __table_args__ = (
        db.UniqueConstraint('annotator_id', 'error_id', 
                           name='_annotator_error_instance_uc'),
    )
    
    def to_dict(self):
        return {
            'id': self.id,
            'errorId': self.error_id,
            'annotatorId': self.annotator_id,
            'modelName': self.model_name,
            'utteranceId': self.utterance_id,
            'errorType': self.error_type,
            'errorMatch': self.error_match,
            'taxonomy': self.taxonomy,
            'errorClass': self.error_class or [],
            'severity': self.severity,
            'timestamp': self.timestamp.isoformat() if self.timestamp else None,
            'utteranceIndex': self.utterance_index,
            'startIdx': self.start_idx,
            'endIdx': self.end_idx,
            'source': self.source or 'auto',
            'context': {
                'humanTranscript': self.human_transcript,
                'humanTranscriptNER': self.human_transcript_ner,
                'asrTranscript': self.asr_transcript,
                'asrReconstructed': self.asr_reconstructed
            }
        }


class AnnotationProgress(db.Model):
    """Track annotation progress for each annotator per model."""
    __tablename__ = 'annotation_progress'
    
    id = db.Column(db.Integer, primary_key=True)
    annotator_id = db.Column(db.String(50), db.ForeignKey('annotators.annotator_id'), 
                            nullable=False, index=True)
    model_name = db.Column(db.String(50), nullable=False, index=True)  # whisper, phi4, etc.
    current_utterance_index = db.Column(db.Integer, default=0)
    completed_utterances = db.Column(JSON, default=list)  # List of utterance_ids
    last_accessed = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    
    # Composite unique constraint: one progress record per annotator per model
    __table_args__ = (
        db.UniqueConstraint('annotator_id', 'model_name', name='uix_annotator_model_progress'),
    )
    
    def to_dict(self):
        return {
            'annotatorId': self.annotator_id,
            'modelName': self.model_name,
            'currentUtteranceIndex': self.current_utterance_index,
            'completedUtterances': self.completed_utterances or [],
            'lastAccessed': self.last_accessed.isoformat() if self.last_accessed else None
        }


class SessionPool(db.Model):
    """Which sessions an admin may assign in the dated full-scale round (released) and which are held back."""
    __tablename__ = 'session_pool'

    utterance_id = db.Column(db.String(200), primary_key=True)
    region = db.Column(db.String(20), nullable=False, index=True)
    source = db.Column(db.String(50))
    released = db.Column(db.Boolean, default=False, nullable=False)
    reason = db.Column(db.String(100))


class Assignment(db.Model):
    """An admin's decision that one annotator annotates one session under one model."""
    __tablename__ = 'assignments'

    id = db.Column(db.Integer, primary_key=True)
    annotator_id = db.Column(db.String(50), db.ForeignKey('annotators.annotator_id'), nullable=False, index=True)
    model_name = db.Column(db.String(50), nullable=False, index=True)
    utterance_id = db.Column(db.String(200), nullable=False, index=True)
    assigned_by = db.Column(db.String(50))
    assigned_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('annotator_id', 'model_name', 'utterance_id', name='uix_assignment'),
    )
