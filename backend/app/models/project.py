from datetime import datetime
from app import db

class Project(db.Model):
    """Project model for managing QC analysis projects"""
    __tablename__ = 'projects'
    
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    
    # File paths
    qc_file_path = db.Column(db.String(500), nullable=True)
    questions_dir_path = db.Column(db.String(500), nullable=True)
    
    # Configuration
    use_openai = db.Column(db.Boolean, default=True)
    openai_model = db.Column(db.String(50), default='gpt-4o-mini')
    temperature = db.Column(db.Float, default=0.0)
    chapter_filter = db.Column(db.String(200), nullable=True)
    stage_filter = db.Column(db.String(200), nullable=True)
    
    # Status
    status = db.Column(db.String(20), default='created')  # created, processing, completed, failed
    progress = db.Column(db.Integer, default=0)  # 0-100
    
    # Metadata
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    completed_at = db.Column(db.DateTime, nullable=True)
    
    # Relationships
    analyses = db.relationship('Analysis', backref='project', lazy='dynamic', cascade='all, delete-orphan')
    reports = db.relationship('Report', backref='project', lazy='dynamic', cascade='all, delete-orphan')
    
    def to_dict(self):
        """Convert to dictionary for JSON serialization"""
        return {
            'id': self.id,
            'name': self.name,
            'description': self.description,
            'user_id': self.user_id,
            'qc_file_path': self.qc_file_path,
            'questions_dir_path': self.questions_dir_path,
            'use_openai': self.use_openai,
            'openai_model': self.openai_model,
            'temperature': self.temperature,
            'chapter_filter': self.chapter_filter,
            'stage_filter': self.stage_filter,
            'status': self.status,
            'progress': self.progress,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None,
            'completed_at': self.completed_at.isoformat() if self.completed_at else None
        }
    
    def __repr__(self):
        return f'<Project {self.name}>'
