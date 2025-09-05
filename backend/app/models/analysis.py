from datetime import datetime
from app import db
import json

class Analysis(db.Model):
    """Analysis model for storing analysis sessions"""
    __tablename__ = 'analyses'
    
    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    
    # Analysis configuration
    analysis_type = db.Column(db.String(50), default='full')  # full, chapter, stage
    target_chapter = db.Column(db.String(200), nullable=True)
    target_stage = db.Column(db.String(200), nullable=True)
    
    # Status and progress
    status = db.Column(db.String(20), default='pending')  # pending, running, completed, failed
    progress = db.Column(db.Integer, default=0)  # 0-100
    current_step = db.Column(db.String(100), nullable=True)
    
    # Results summary
    total_nodes = db.Column(db.Integer, default=0)
    processed_nodes = db.Column(db.Integer, default=0)
    total_questions = db.Column(db.Integer, default=0)
    processed_questions = db.Column(db.Integer, default=0)
    
    # Error handling
    error_message = db.Column(db.Text, nullable=True)
    retry_count = db.Column(db.Integer, default=0)
    
    # Timing
    started_at = db.Column(db.DateTime, nullable=True)
    completed_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    
    # Relationships
    results = db.relationship('AnalysisResult', backref='analysis', lazy='dynamic', cascade='all, delete-orphan')
    
    def to_dict(self):
        """Convert to dictionary for JSON serialization"""
        return {
            'id': self.id,
            'project_id': self.project_id,
            'analysis_type': self.analysis_type,
            'target_chapter': self.target_chapter,
            'target_stage': self.target_stage,
            'status': self.status,
            'progress': self.progress,
            'current_step': self.current_step,
            'total_nodes': self.total_nodes,
            'processed_nodes': self.processed_nodes,
            'total_questions': self.total_questions,
            'processed_questions': self.processed_questions,
            'error_message': self.error_message,
            'retry_count': self.retry_count,
            'started_at': self.started_at.isoformat() if self.started_at else None,
            'completed_at': self.completed_at.isoformat() if self.completed_at else None,
            'created_at': self.created_at.isoformat() if self.created_at else None
        }
    
    def __repr__(self):
        return f'<Analysis {self.id} - {self.status}>'

class AnalysisResult(db.Model):
    """Analysis result model for storing detailed scoring results"""
    __tablename__ = 'analysis_results'
    
    id = db.Column(db.Integer, primary_key=True)
    analysis_id = db.Column(db.Integer, db.ForeignKey('analyses.id'), nullable=False)
    
    # Node information
    node_id = db.Column(db.String(100), nullable=False)
    chapter = db.Column(db.String(200), nullable=True)
    stage_topic = db.Column(db.String(200), nullable=True)
    eol_text = db.Column(db.Text, nullable=True)
    
    # Scoring method
    scoring_method = db.Column(db.String(20), default='openai')  # openai, heuristic
    
    # Question-level results (stored as JSON)
    per_question_data = db.Column(db.Text, nullable=True)  # JSON string
    
    # Node-level summary scores
    num_questions = db.Column(db.Integer, default=0)
    num_mcqs = db.Column(db.Integer, default=0)
    mcq_ratio = db.Column(db.Float, default=0.0)
    
    # Average scores (1-3 scale)
    lo_alignment = db.Column(db.Float, nullable=True)
    eol_alignment = db.Column(db.Float, nullable=True)
    clarity = db.Column(db.Float, nullable=True)
    distractor_quality = db.Column(db.Float, nullable=True)
    interactive_variety = db.Column(db.Float, nullable=True)
    diversity_of_types = db.Column(db.Float, nullable=True)
    mcq_cap = db.Column(db.Float, nullable=True)
    total_score = db.Column(db.Float, nullable=True)
    
    # Comments and examples
    comment = db.Column(db.Text, nullable=True)
    low_scoring_examples = db.Column(db.Text, nullable=True)
    
    # Metadata
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    
    def set_per_question_data(self, data):
        """Set per-question data as JSON string"""
        self.per_question_data = json.dumps(data) if data else None
    
    def get_per_question_data(self):
        """Get per-question data as Python object"""
        if self.per_question_data:
            return json.loads(self.per_question_data)
        return []
    
    def to_dict(self):
        """Convert to dictionary for JSON serialization"""
        return {
            'id': self.id,
            'analysis_id': self.analysis_id,
            'node_id': self.node_id,
            'chapter': self.chapter,
            'stage_topic': self.stage_topic,
            'eol_text': self.eol_text,
            'scoring_method': self.scoring_method,
            'per_question_data': self.get_per_question_data(),
            'num_questions': self.num_questions,
            'num_mcqs': self.num_mcqs,
            'mcq_ratio': self.mcq_ratio,
            'lo_alignment': self.lo_alignment,
            'eol_alignment': self.eol_alignment,
            'clarity': self.clarity,
            'distractor_quality': self.distractor_quality,
            'interactive_variety': self.interactive_variety,
            'diversity_of_types': self.diversity_of_types,
            'mcq_cap': self.mcq_cap,
            'total_score': self.total_score,
            'comment': self.comment,
            'low_scoring_examples': self.low_scoring_examples,
            'created_at': self.created_at.isoformat() if self.created_at else None
        }
    
    def __repr__(self):
        return f'<AnalysisResult {self.node_id} - {self.scoring_method}>'
