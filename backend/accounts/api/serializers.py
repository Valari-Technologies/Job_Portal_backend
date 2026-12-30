import re
import base64
from django.contrib.auth.models import update_last_login
from io import BytesIO

from rest_framework import serializers
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils import timezone
from django.db import IntegrityError, transaction
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer, TokenRefreshSerializer
from rest_framework_simplejwt.exceptions import InvalidToken
from rest_framework_simplejwt.tokens import RefreshToken
from ..authentication import is_token_revoked
from ..models import (
    Role, UserRole, AdminProfile, CandidateProfile, HRProfile, Education, Experience,
    Resume, Skill, CandidateSkill, EmployerVerification, EmployerTrust, Location,
    AuditEvent, JobCategory, Job, JobReview, JobLocation, JobSkill, WorkMode, EmploymentType,
    Notification, JobReport, Application, ApplicationStatusHistory, ApplicationMessage,
    Interview, SavedJob, JobRecommendation, CandidateActivity
)
from ..services.resume_links import resume_file_url
from ..services.audit_service import log_audit_event

User = get_user_model()


def encode_image_to_data_url(file_obj, max_size=(400, 400)):
    """
    Compresses an uploaded image file into a lightweight JPEG data URL
    so avatars persist in PostgreSQL across ephemeral container restarts.
    """
    if not file_obj:
        return None
    try:
        from PIL import Image
        pos = file_obj.tell() if hasattr(file_obj, 'tell') else None
        if hasattr(file_obj, 'seek'):
            file_obj.seek(0)
        img = Image.open(file_obj)
        if img.mode in ('RGBA', 'LA', 'P'):
            bg = Image.new('RGB', img.size, (255, 255, 255))
            if img.mode == 'P':
                img = img.convert('RGBA')
            bg.paste(img, mask=img.split()[-1] if img.mode in ('RGBA', 'LA') else None)
            img = bg
        elif img.mode != 'RGB':
            img = img.convert('RGB')
        img.thumbnail(max_size)
        buf = BytesIO()
        img.save(buf, format='JPEG', quality=82, optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode('ascii')
        if pos is not None and hasattr(file_obj, 'seek'):
            file_obj.seek(pos)
        return f"data:image/jpeg;base64,{b64}"
    except Exception:
        try:
            if hasattr(file_obj, 'seek'):
                file_obj.seek(0)
            raw = file_obj.read()
            if len(raw) <= 1024 * 1024:
                content_type = getattr(file_obj, 'content_type', None) or 'image/jpeg'
                return f"data:{content_type};base64,{base64.b64encode(raw).decode('ascii')}"
        except Exception:
            pass
    return None


def _normalize_photo_url(val, request=None):
    if not val or not isinstance(val, str):
        return None
    val = val.strip()
    if not val:
        return None
    if val.startswith('data:image/'):
        return val
    # Drop dead localhost URLs when running on a remote host
    if request and ('127.0.0.1' in val or 'localhost' in val):
        host = request.get_host() if hasattr(request, 'get_host') else ''
        if host and '127.0.0.1' not in host and 'localhost' not in host:
            return None
    if val.startswith('http://') and '.onrender.com' in val:
        val = 'https://' + val[len('http://'):]
    if val.startswith('http://') or val.startswith('https://'):
        return val
    if request:
        uri = request.build_absolute_uri(val)
        if uri.startswith('http://') and '.onrender.com' in uri:
            uri = 'https://' + uri[len('http://'):]
        return uri
    return val


def resolve_user_photo(user, request=None):
    """
    Resolves the best persistent photo URL for any User (Candidate, HR, or Admin).
    Prioritizes DB-backed data URLs over ephemeral disk files, while still
    supporting valid files on disk and external HTTPS URLs.
    """
    if not user:
        return None

    # 1. Check DB-persisted data URL in role profile extra_data
    for attr in ('candidate_profile', 'hr_profile', 'admin_profile'):
        prof = getattr(user, attr, None)
        if prof and isinstance(getattr(prof, 'extra_data', None), dict):
            data_url = prof.extra_data.get('avatar_data_url')
            if isinstance(data_url, str) and data_url.startswith('data:image/'):
                return data_url

    # 2. Check ImageField on User only if file actually exists in storage
    pic = getattr(user, 'profile_picture', None)
    if pic and getattr(pic, 'name', None):
        try:
            if pic.storage.exists(pic.name):
                return _normalize_photo_url(pic.url, request)
        except Exception:
            pass

    # 3. Check legacy/string photo fields on profiles
    cp = getattr(user, 'candidate_profile', None)
    if cp and getattr(cp, 'profile_photo', None):
        resolved = _normalize_photo_url(cp.profile_photo, request)
        if resolved:
            return resolved

    hr = getattr(user, 'hr_profile', None)
    if hr and getattr(hr, 'company_logo', None):
        resolved = _normalize_photo_url(hr.company_logo, request)
        if resolved:
            return resolved

    return None


from ..services import two_factor, login_guard

class UserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = (
            'id',
            'username',
            'email',
            'first_name',
            'last_name',
            'role',
            'phone_number',
            'profile_picture',
            'created_at',
            'updated_at'
        )
        read_only_fields = ('id', 'role', 'created_at', 'updated_at')


class JobCategorySerializer(serializers.ModelSerializer):
    parent_name = serializers.CharField(source='parent.name', read_only=True, default=None)
    children_count = serializers.SerializerMethodField()
    skills_count = serializers.SerializerMethodField()
    jobs_count = serializers.SerializerMethodField()

    class Meta:
        model = JobCategory
        fields = (
            'id',
            'name',
            'parent',
            'parent_name',
            'description',
            'is_active',
            'sort_order',
            'children_count',
            'skills_count',
            'jobs_count',
            'created_at',
            'updated_at',
        )

    def get_children_count(self, obj):
        return obj.children.count()

    def get_skills_count(self, obj):
        return obj.skills.count()

    def get_jobs_count(self, obj):
        return obj.jobs.count() if hasattr(obj, 'jobs') else 0

    def validate_name(self, value):
        name = value.strip()
        if not name:
            raise serializers.ValidationError("Category name is required.")
        if len(name) < 2:
            raise serializers.ValidationError("Category name must be at least 2 characters long.")
        return name

    def validate_description(self, value):
        desc = (value or '').strip()
        if not desc:
            raise serializers.ValidationError("Description is required.")
        if len(desc) < 3:
            raise serializers.ValidationError("Description must be at least 3 characters long.")
        return desc

    def validate(self, attrs):
        name = attrs.get('name', getattr(self.instance, 'name', '')).strip()
        parent = attrs.get('parent', getattr(self.instance, 'parent', None))

        qs = JobCategory.objects.filter(name__iexact=name)
        if parent is None:
            qs = qs.filter(parent__isnull=True)
        else:
            qs = qs.filter(parent=parent)

        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)

        if qs.exists():
            parent_text = f"under category '{parent.name}'" if parent else "as a top-level category"
            raise serializers.ValidationError({'name': f"A category named '{name}' already exists {parent_text}."})

        if parent and parent.parent is not None:
            raise serializers.ValidationError({'parent': f"'{parent.name}' is already a subcategory. Subcategories cannot have nested subcategories. Please choose a top-level parent category."})

        if self.instance and parent:
            if parent.pk == self.instance.pk:
                raise serializers.ValidationError({'parent': "A category cannot be its own parent."})

            curr = parent
            visited = set()
            while curr is not None:
                if curr.pk in visited:
                    break
                visited.add(curr.pk)
                if curr.pk == self.instance.pk:
                    raise serializers.ValidationError({'parent': "Cannot select a child or descendant category as the parent."})
                curr = curr.parent

        return attrs


class SkillSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(source='category.name', read_only=True, default=None)
    candidates_count = serializers.SerializerMethodField()
    jobs_count = serializers.SerializerMethodField()

    class Meta:
        model = Skill
        fields = (
            'id',
            'name',
            'category',
            'category_name',
            'is_active',
            'candidates_count',
            'jobs_count',
            'created_at',
            'updated_at',
        )

    def get_candidates_count(self, obj):
        return obj.candidate_skills.count()

    def get_jobs_count(self, obj):
        return obj.job_skills.count()

    def validate_name(self, value):
        name = value.strip()
        if not name:
            raise serializers.ValidationError("Skill name is required.")
        if len(name) < 2:
            raise serializers.ValidationError("Skill name must be at least 2 characters long.")

        qs = Skill.objects.filter(name__iexact=name)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError(f"A skill named '{name}' already exists.")

        return name


class CandidateSkillSerializer(serializers.ModelSerializer):
    skill = SkillSerializer(read_only=True)
    skill_id = serializers.PrimaryKeyRelatedField(
        queryset=Skill.objects.all(),
        write_only=True,
        source='skill'
    )

    class Meta:
        model = CandidateSkill
        fields = (
            'id',
            'skill',
            'skill_id',
            'proficiency_level',
            'created_at',
            'updated_at'
        )


class EducationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Education
        fields = (
            'id',
            'college',
            'degree',
            'field_of_study',
            'graduation_year',
            'cgpa',
            'created_at',
            'updated_at'
        )


class ExperienceSerializer(serializers.ModelSerializer):
    class Meta:
        model = Experience
        fields = (
            'id',
            'company',
            'designation',
            'start_date',
            'end_date',
            'description',
            'created_at',
            'updated_at'
        )


class ResumeSerializer(serializers.ModelSerializer):
    file_url = serializers.SerializerMethodField()

    class Meta:
        model = Resume
        fields = (
            'id',
            'file_path',
            'file_url',
            'file_name',
            'is_default',
            'uploaded_at',
            'created_at',
            'updated_at'
        )

    def to_representation(self, instance):
        # file_path is for uploading; reading it back gives the same checked link.
        data = super().to_representation(instance)
        data['file_path'] = data['file_url']
        return data

    def get_file_url(self, obj):
        request = self.context.get('request')
        if obj.pk and (obj.file_data or obj.file_path):
            return resume_file_url(obj, request)
        if obj.file_url:
            return obj.file_url
        if obj.file_path:
            try:
                return request.build_absolute_uri(obj.file_path.url) if request else obj.file_path.url
            except Exception:
                return str(obj.file_path)
        return None


class CandidateProfileSerializer(serializers.ModelSerializer):
    educations = EducationSerializer(many=True, read_only=True)
    experiences = ExperienceSerializer(many=True, read_only=True)
    resumes = ResumeSerializer(many=True, read_only=True)
    candidate_skills = CandidateSkillSerializer(many=True, read_only=True)

    class Meta:
        model = CandidateProfile
        fields = (
            'id',
            'phone',
            'dob',
            'gender',
            'address',
            'city',
            'state',
            'college',
            'degree',
            'graduation_year',
            'experience_total',
            'profile_completed',
            'educations',
            'experiences',
            'resumes',
            'candidate_skills',
            'created_at',
            'updated_at'
        )
        read_only_fields = ('id', 'created_at', 'updated_at')


class HRProfileSerializer(serializers.ModelSerializer):
    class Meta:
        model = HRProfile
        fields = (
            'id',
            'company_name',
            'company_email',
            'company_phone',
            'company_website',
            'website',
            'company_address',
            'company_description',
            'company_logo',
            'location_id',
            'primary_contact_name',
            'mobile_number',
            'profile_photo',
            'date_of_birth',
            'dob',
            'gender',
            'expected_salary_min',
            'expected_salary_max',
            'preferred_job_type',
            'preferred_work_mode_id',
            'company_website',
            'company_address',
            'designation'
        )
        read_only_fields = ('id', '')


FULL_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z .'-]*$")
PHONE_RE = re.compile(r'^\+?\d{10,15}$')


class CandidateRegisterSerializer(serializers.ModelSerializer):
    """
    Registration serializer for the public "Create Account" form.

    Accepts the camelCase field names used by the frontend form and maps them
    onto the User model (username is derived from the email address).
    """
    fullName = serializers.CharField(write_only=True, max_length=150)
    email = serializers.EmailField(write_only=True, max_length=150)
    phoneNumber = serializers.CharField(write_only=True, max_length=20)
    password = serializers.CharField(
        write_only=True,
        style={'input_type': 'password'}
    )
    confirmPassword = serializers.CharField(
        write_only=True,
        style={'input_type': 'password'}
    )
    agreeToTerms = serializers.BooleanField(write_only=True)

    class Meta:
        model = User
        fields = (
            'fullName',
            'email',
            'phoneNumber',
            'password',
            'confirmPassword',
            'agreeToTerms',
        )

    def to_internal_value(self, data):
        role_input = data.get('role')
        if role_input and role_input != User.Role.CANDIDATE:
            raise serializers.ValidationError({"role": "Public registration cannot assign privileged roles."})
        return super().to_internal_value(data)

    def validate_fullName(self, value):
        full_name = ' '.join(value.split())

        if len(full_name) < 3:
            raise serializers.ValidationError(
                "Full name must be at least 3 characters long."
            )
        if not FULL_NAME_RE.match(full_name):
            raise serializers.ValidationError(
                "Full name may only contain letters, spaces, apostrophes, hyphens and periods."
            )
        return full_name

    def validate_email(self, value):
        email = User.objects.normalize_email(value).lower()

        # email is not unique at the DB level on AbstractUser, and username is
        # derived from it, so both columns have to be checked.
        if User.objects.filter(email__iexact=email).exists() or \
                User.objects.filter(username__iexact=email).exists():
            raise serializers.ValidationError(
                "A user with this email already exists."
            )
        return email

    def validate_phoneNumber(self, value):
        # Accept the usual human separators, then validate the digits.
        phone = re.sub(r'[\s()\-\.]', '', value)

        if not PHONE_RE.match(phone):
            raise serializers.ValidationError(
                "Enter a valid phone number (10 to 15 digits, optionally prefixed with +)."
            )
        return phone

    def validate_agreeToTerms(self, value):
        if not value:
            raise serializers.ValidationError(
                "You must accept the Terms & Conditions to create an account."
            )
        return value

    def validate(self, attrs):
        password = attrs.get('password')
        confirm_password = attrs.get('confirmPassword')

        if password != confirm_password:
            raise serializers.ValidationError(
                {"confirmPassword": "Passwords do not match."}
            )

        # AUTH_PASSWORD_VALIDATORS are not applied by create_user(), so run them
        # here against an unsaved user so similarity checks have something to
        # compare against.
        full_name = attrs.get('fullName', '')
        names = full_name.split(' ', 1)
        candidate = User(
            username=attrs.get('email', ''),
            email=attrs.get('email', ''),
            first_name=names[0] if names else '',
            last_name=names[1] if len(names) > 1 else ''
        )
        try:
            validate_password(password, candidate)
        except DjangoValidationError as exc:
            raise serializers.ValidationError({"password": list(exc.messages)})

        return attrs

    def create(self, validated_data):
        validated_data.pop('confirmPassword', None)
        validated_data.pop('agreeToTerms', None)
        full_name = validated_data.pop('fullName')
        phone_number = validated_data.pop('phoneNumber')

        names = full_name.split(' ', 1)
        email = validated_data['email']

        # Generate a unique username based on the full name
        base_username = full_name.strip()
        username = base_username
        counter = 1
        while User.objects.filter(username__iexact=username).exists() or User.objects.filter(email__iexact=username).exists():
            username = f"{base_username} {counter}"
            counter += 1

        validated_data['username'] = username
        validated_data['first_name'] = names[0]
        validated_data['last_name'] = names[1] if len(names) > 1 else ''
        validated_data['phone_number'] = phone_number
        validated_data['role'] = User.Role.CANDIDATE

        with transaction.atomic():
            try:
                user = User.objects.create_user(**validated_data)
            except IntegrityError:
                raise serializers.ValidationError(
                    {"email": "A user with this email already exists."}
                )

            # The post_save signal creates the CandidateProfile; mirror the
            # phone number onto it so profile screens have it from day one.
            profile, _ = CandidateProfile.objects.get_or_create(user=user)
            profile.phone = phone_number
            profile.save(update_fields=['phone', 'updated_at'])

            log_audit_event(
                actor=user,
                action='USER_REGISTER',
                target_type='User',
                target_id=user.id,
                target_repr=f"{user.email} (Candidate)",
                outcome='SUCCESS',
                description=f"Candidate registered account: {user.email}",
                request=self.context.get('request')
            )

        return user

    def to_representation(self, instance):
        # Every input field is write_only, so build the response from the
        # created user instead of echoing the payload back.
        return {
            'id': instance.id,
            'fullName': f"{instance.first_name} {instance.last_name}".strip(),
            'email': instance.email,
            'phoneNumber': instance.phone_number,
            'role': instance.role
        }


def release_deleted_user_identity(user):
    """
    Archive email, username, phone_number and the Google sign-in link of a DELETED user, so those
    can be used by a new account. A deleted account must never be found again by "Continue with Google".
    """
    if not user or user.status != User.Status.DELETED:
        return
    import time
    ts = int(time.time())
    prefix = f"deleted_{user.id}_{ts}_"
    update_fields = []
    if user.email and not str(user.email).startswith("deleted_"):
        user.email = f"{prefix}{user.email}"[:254]
        update_fields.append('email')
    if user.username and not str(user.username).startswith("deleted_"):
        user.username = f"{prefix}{user.username}"[:150]
        update_fields.append('username')
    if user.phone_number:
        user.phone_number = None
        update_fields.append('phone_number')
    if user.provider or user.provider_user_id:
        user.provider = None
        user.provider_user_id = None
        update_fields += ['provider', 'provider_user_id']
    if update_fields:
        user.save(update_fields=update_fields)


class AdminCreateUserSerializer(serializers.ModelSerializer):
    """
    Serializer used by Super Admin to create ADMIN or HR accounts.
    """
    password = serializers.CharField(write_only=True, required=False, allow_blank=True, allow_null=True, style={'input_type': 'password'})
    confirm_password = serializers.CharField(write_only=True, required=False, allow_blank=True, allow_null=True, style={'input_type': 'password'})
    confirmPassword = serializers.CharField(write_only=True, required=False, allow_blank=True, allow_null=True, style={'input_type': 'password'})
    send_invite = serializers.BooleanField(required=False, default=False, write_only=True)
    full_name = serializers.CharField(required=False, allow_blank=True)
    fullName = serializers.CharField(required=False, allow_blank=True)
    name = serializers.CharField(required=False, allow_blank=True)
    role = serializers.ChoiceField(choices=[(User.Role.ADMIN, 'Admin'), (User.Role.HR, 'HR'), (User.Role.CANDIDATE, 'Candidate')], default=User.Role.ADMIN)
    status = serializers.ChoiceField(choices=User.Status.choices, default=User.Status.ACTIVE, required=False)
    account_status = serializers.CharField(required=False, allow_blank=True)
    account_email = serializers.CharField(write_only=True, required=False, allow_blank=True)
    company_name = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    designation = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    industry = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    company_type = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    company_email = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    company_phone = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    company_website = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    website = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    linkedin_url = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    linkedin = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    company_address = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    company_description = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    company_logo = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    location_id = serializers.IntegerField(required=False, allow_null=True)
    primary_contact_name = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    mobile_number = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    profile_photo = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    date_of_birth = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    dob = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    gender = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    expected_salary_min = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    expected_salary_max = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    preferred_job_type = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    preferred_work_mode = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    preferred_work_mode_id = serializers.IntegerField(required=False, allow_null=True)

    class Meta:
        model = User
        fields = (
            'email',
            'account_email',
            'password',
            'confirm_password',
            'confirmPassword',
            'send_invite',
            'full_name',
            'fullName',
            'name',
            'first_name',
            'last_name',
            'phone_number',
            'role',
            'status',
            'account_status',
            'company_name',
            'company_email',
            'company_phone',
            'company_website',
            'website',
            'linkedin_url',
            'linkedin',
            'company_address',
            'company_description',
            'company_logo',
            'location_id',
            'primary_contact_name',
            'mobile_number',
            'profile_photo',
            'date_of_birth',
            'dob',
            'gender',
            'expected_salary_min',
            'expected_salary_max',
            'preferred_job_type',
            'preferred_work_mode',
            'preferred_work_mode_id',
            'designation',
            'industry',
            'company_type',
        )

    def to_internal_value(self, data):
        if isinstance(data, dict):
            data = data.copy()
            if not data.get('email') and data.get('account_email'):
                data['email'] = data['account_email']
            if not data.get('account_email') and data.get('email'):
                data['account_email'] = data['email']

            raw_email = (data.get('email') or '').strip().lower()
            if raw_email:
                for deleted_user in User.objects.filter(email__iexact=raw_email, status=User.Status.DELETED):
                    release_deleted_user_identity(deleted_user)

            raw_phone = (data.get('phone_number') or data.get('mobile_number') or '').strip()
            if raw_phone:
                for deleted_user in User.objects.filter(phone_number=raw_phone, status=User.Status.DELETED):
                    release_deleted_user_identity(deleted_user)
        return super().to_internal_value(data)

    def validate_email(self, value):
        email = value.lower().strip()
        existing = User.objects.exclude(status=User.Status.DELETED).filter(email__iexact=email).first()
        if existing:
            raise serializers.ValidationError(
                f"An account ({existing.role}) with this email address already exists. Please choose a different account email."
            )
        return email

    def validate_role(self, value):
        if value not in [User.Role.ADMIN, User.Role.HR, User.Role.CANDIDATE]:
            raise serializers.ValidationError("Only ADMIN, HR, or CANDIDATE roles can be created by Super Admin.")
        return value

    def validate(self, attrs):
        send_invite = bool(attrs.get('send_invite'))
        password = attrs.get('password')
        confirm_password = attrs.get('confirmPassword') or attrs.get('confirm_password')

        if not send_invite:
            if not password:
                raise serializers.ValidationError({"password": "Password is required."})
            if confirm_password and password != confirm_password:
                raise serializers.ValidationError({"confirmPassword": "Passwords do not match."})

        phone = (attrs.get('phone_number') or attrs.get('mobile_number') or '').strip()
        if phone and User.objects.exclude(status=User.Status.DELETED).filter(phone_number=phone).exists():
            raise serializers.ValidationError({"phone_number": "An account with this mobile number already exists. Please use a different mobile number."})

        if not send_invite:
            # Apply Django password validators
            raw_name = attrs.get('full_name') or attrs.get('fullName') or attrs.get('name') or f"{attrs.get('first_name', '')} {attrs.get('last_name', '')}".strip()
            names = raw_name.split(' ', 1) if raw_name else ['', '']
            dummy_user = User(
                username=attrs.get('email', ''),
                email=attrs.get('email', ''),
                first_name=names[0],
                last_name=names[1] if len(names) > 1 else ''
            )
            try:
                validate_password(password, dummy_user)
            except DjangoValidationError as exc:
                raise serializers.ValidationError({"password": list(exc.messages)})

        return attrs

    def create(self, validated_data):
        validated_data.pop('account_email', None)
        validated_data.pop('confirmPassword', None)
        validated_data.pop('confirm_password', None)
        send_invite = bool(validated_data.pop('send_invite', False))
        if send_invite or not validated_data.get('password'):
            validated_data['password'] = None
        company_name = validated_data.pop('company_name', None)
        industry = validated_data.pop('industry', None)
        company_type = validated_data.pop('company_type', None)
        company_email = validated_data.pop('company_email', None)
        company_phone = validated_data.pop('company_phone', None)
        company_website = validated_data.pop('company_website', None) or validated_data.pop('website', None)
        linkedin_url = validated_data.pop('linkedin_url', None) or validated_data.pop('linkedin', None)
        company_address = validated_data.pop('company_address', None)
        company_description = validated_data.pop('company_description', None)
        company_logo = validated_data.pop('company_logo', None)
        location_id = validated_data.pop('location_id', None)
        primary_contact_name = validated_data.pop('primary_contact_name', None)
        mobile_number = validated_data.pop('mobile_number', None)
        profile_photo = validated_data.pop('profile_photo', None)
        date_of_birth = validated_data.pop('date_of_birth', None) or validated_data.pop('dob', None)
        gender = validated_data.pop('gender', None)
        expected_salary_min = validated_data.pop('expected_salary_min', None)
        expected_salary_max = validated_data.pop('expected_salary_max', None)
        preferred_job_type = validated_data.pop('preferred_job_type', None)
        preferred_work_mode = validated_data.pop('preferred_work_mode', None)
        preferred_work_mode_id = validated_data.pop('preferred_work_mode_id', None)
        if mobile_number and not validated_data.get('phone_number'):
            validated_data['phone_number'] = mobile_number
        designation = validated_data.pop('designation', None)

        raw_status = validated_data.pop('account_status', None)
        if raw_status:
            status_upper = raw_status.upper().strip()
            if status_upper in dict(User.Status.choices):
                validated_data['status'] = status_upper
            elif status_upper == 'ACTIVE' or raw_status.lower() == 'active':
                validated_data['status'] = User.Status.ACTIVE
            elif status_upper == 'INACTIVE' or raw_status.lower() == 'inactive':
                validated_data['status'] = User.Status.INACTIVE

        raw_name = validated_data.pop('full_name', None) or validated_data.pop('fullName', None) or validated_data.pop('name', None)
        if raw_name:
            names = raw_name.strip().split(' ', 1)
            validated_data['first_name'] = names[0]
            validated_data['last_name'] = names[1] if len(names) > 1 else ''

        email = validated_data['email'].lower().strip()
        validated_data['email'] = email

        request = self.context.get('request')
        creator = request.user if request and request.user.is_authenticated else None

        first_name = validated_data.get('first_name', '')
        last_name = validated_data.get('last_name', '')
        full_name = f"{first_name} {last_name}".strip() or email.split('@')[0]

        base_username = full_name
        username = base_username
        counter = 1
        while User.objects.filter(username__iexact=username).exists() or User.objects.filter(email__iexact=username).exists():
            username = f"{base_username} {counter}"
            counter += 1

        validated_data['username'] = username
        validated_data['created_by'] = creator

        with transaction.atomic():
            user = User.objects.create_user(**validated_data)
            
            # Ensure UserRole mapping is synced
            role_obj, _ = Role.objects.get_or_create(
                name=user.role,
                defaults={"description": f"{user.get_role_display()} role"}
            )
            UserRole.objects.get_or_create(user=user, role=role_obj)

            # Ensure AdminProfile or HRProfile row is created transactionally
            if user.role == User.Role.ADMIN:
                from accounts.models import AdminProfile
                admin_prof, _ = AdminProfile.objects.get_or_create(
                    user=user,
                    defaults={
                        "name": full_name,
                        "email": user.email,
                        "status": user.status
                    }
                )
                admin_prof.name = full_name
                admin_prof.email = user.email
                admin_prof.status = user.status
                admin_prof.save()
            elif user.role == User.Role.CANDIDATE:
                profile, _ = CandidateProfile.objects.get_or_create(user=user)
                if full_name:
                    profile.full_name = full_name
                if user.phone_number:
                    profile.phone = user.phone_number
                if profile_photo:
                    if isinstance(profile_photo, str) and profile_photo.startswith('data:image/'):
                        extra = dict(profile.extra_data or {})
                        extra['avatar_data_url'] = profile_photo
                        profile.extra_data = extra
                    else:
                        profile.profile_photo = profile_photo
                if date_of_birth:
                    profile.dob = date_of_birth
                    try:
                        from datetime import date
                        profile.date_of_birth = date.fromisoformat(str(date_of_birth).strip())
                    except ValueError:
                        pass
                if gender:
                    profile.gender = gender
                if location_id:
                    profile.location_id = location_id
                if expected_salary_min is not None:
                    profile.expected_salary_min = expected_salary_min
                if expected_salary_max is not None:
                    profile.expected_salary_max = expected_salary_max
                if preferred_job_type:
                    profile.preferred_job_type = preferred_job_type
                if preferred_work_mode_id:
                    profile.preferred_work_mode_id = preferred_work_mode_id
                elif preferred_work_mode and str(preferred_work_mode).strip():
                    from accounts.models import WorkMode
                    wm_name = str(preferred_work_mode).strip()
                    wm_obj = WorkMode.objects.filter(name__iexact=wm_name).first()
                    if not wm_obj:
                        wm_obj = WorkMode.objects.create(name=wm_name)
                    profile.preferred_work_mode = wm_obj
                profile.save()
            elif user.role == User.Role.HR:
                profile, _ = HRProfile.objects.get_or_create(user=user)
                if company_name:
                    profile.company_name = company_name
                if company_email:
                    profile.company_email = company_email
                elif user.email:
                    profile.company_email = user.email
                if company_phone:
                    profile.company_phone = company_phone
                elif user.phone_number:
                    profile.company_phone = user.phone_number
                if company_website:
                    profile.company_website = company_website
                if company_address:
                    profile.company_address = company_address
                if company_description:
                    profile.company_description = company_description
                logo_val = company_logo or profile_photo
                extra = dict(profile.extra_data or {})
                if logo_val:
                    if isinstance(logo_val, str) and logo_val.startswith('data:image/'):
                        extra['avatar_data_url'] = logo_val
                    else:
                        profile.company_logo = logo_val
                if linkedin_url:
                    extra['linkedin_url'] = linkedin_url.strip()
                if industry and industry.strip():
                    extra['industry'] = industry.strip()
                if company_type and company_type.strip():
                    extra['company_type'] = company_type.strip()
                if extra:
                    profile.extra_data = extra
                if location_id:
                    profile.location_id = location_id
                if designation:
                    profile.designation = designation
                profile.verification_status = 'PENDING'
                profile.trust_level = 'NEW'
                profile.save()

                EmployerVerification.objects.get_or_create(
                    employer=profile,
                    defaults={'verification_status': EmployerVerification.VerificationStatus.PENDING}
                )
                EmployerTrust.objects.get_or_create(
                    employer=profile,
                    defaults={'trust_level': EmployerTrust.TrustLevel.NEW, 'trust_score': 0, 'is_trusted': False}
                )

            log_audit_event(
                actor=creator,
                action='USER_CREATE',
                target_type='User',
                target_id=user.id,
                target_repr=f"{user.email} ({user.role})",
                outcome='SUCCESS',
                description=f"Created {user.get_role_display()} account for {user.email}",
                request=request
            )

        return user

    def to_representation(self, instance):
        return {
            'id': instance.id,
            'username': instance.username,
            'email': instance.email,
            'name': f"{instance.first_name} {instance.last_name}".strip() or instance.username,
            'fullName': f"{instance.first_name} {instance.last_name}".strip() or instance.username,
            'first_name': instance.first_name,
            'last_name': instance.last_name,
            'role': instance.role,
            'status': instance.status,
            'phone_number': instance.phone_number,
            'created_by': instance.created_by.id if instance.created_by else None,
            'created_at': instance.created_at,
        }


class AdminUserSerializer(serializers.ModelSerializer):
    """
    Serializer used by Super Admin to list created Admin accounts safely.
    """
    name = serializers.SerializerMethodField()
    full_name = serializers.SerializerMethodField()
    account_status = serializers.CharField(source='status')
    created_by = serializers.SerializerMethodField()
    profile_photo = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = (
            'id',
            'name',
            'full_name',
            'username',
            'email',
            'role',
            'status',
            'account_status',
            'profile_photo',
            'created_at',
            'created_by'
        )

    def get_profile_photo(self, obj):
        return resolve_user_photo(obj, self.context.get('request'))

    def get_name(self, obj):
        full_name = f"{obj.first_name} {obj.last_name}".strip()
        return full_name if full_name else obj.username

    def get_full_name(self, obj):
        return self.get_name(obj)

    def get_created_by(self, obj):
        if not obj.created_by:
            return None
        cb_name = f"{obj.created_by.first_name} {obj.created_by.last_name}".strip() or obj.created_by.username
        return {
            'id': obj.created_by.id,
            'email': obj.created_by.email,
            'name': cb_name
        }



class SessionTokenRefreshSerializer(TokenRefreshSerializer):
    def validate(self, attrs):
        refresh = RefreshToken(attrs['refresh'])
        user = User.objects.filter(pk=refresh.payload.get('user_id')).first()
        if user is None or is_token_revoked(user, refresh):
            raise InvalidToken('This session was logged out. Please sign in again.')
        return super().validate(attrs)


class CustomTokenObtainPairSerializer(TokenObtainPairSerializer):
    username_field = 'email'
    
    email = serializers.EmailField(write_only=True, max_length=254)
    password = serializers.CharField(write_only=True, max_length=128, style={'input_type': 'password'})
    expected_role = serializers.CharField(write_only=True, required=False, allow_blank=True)
    role = serializers.CharField(write_only=True, required=False, allow_blank=True)

    @classmethod
    def get_token(cls, user):
        token = super().get_token(user)
        token['role'] = user.role
        token['username'] = user.username
        token['email'] = user.email
        token['user_id'] = user.id
        return token

    def validate(self, attrs):
        email = attrs.get('email', '').lower().strip()
        password = attrs.get('password')

        if not email:
            raise serializers.ValidationError({"email": "This field is required."})
        if not password:
            raise serializers.ValidationError({"password": "This field is required."})

        # Validate email format manually since SimpleJWT overrides the email field definition in __init__
        from django.core.validators import validate_email
        from django.core.exceptions import ValidationError as DjangoValidationError
        try:
            validate_email(email)
        except DjangoValidationError:
            raise serializers.ValidationError({"email": "Enter a valid email address."})

        # Too many wrong attempts in a row: lock the account for a while, even for the right password.
        wait = login_guard.minutes_locked(email)
        if wait:
            raise serializers.ValidationError({
                "detail": f"Too many failed sign-in attempts. Please try again in {wait} minute{'s' if wait != 1 else ''}, or reset your password.",
                "code": "LOGIN_LOCKED",
            })

        request = self.context.get('request')

        def fail_inactive(user):
            log_audit_event(
                actor=user, actor_email=email, action='LOGIN_FAILED', target_type='User',
                target_id=user.id, target_repr=email, outcome='FAILED',
                description=f"Failed login attempt for {email}: Account is inactive or suspended",
                request=request,
            )
            raise serializers.ValidationError({"detail": "User account is inactive or suspended."})

        # Authenticate user
        from django.contrib.auth import authenticate
        self.user = authenticate(username=email, password=password)

        if not self.user:
            # Only someone who knows the password is told the account is suspended, so the
            # form cannot be used to find out which emails are registered.
            known = User.objects.filter(email__iexact=email).first()
            if known and known.check_password(password) and (not known.is_active or known.status != User.Status.ACTIVE):
                fail_inactive(known)
            log_audit_event(
                actor=None,
                actor_email=email,
                action='LOGIN_FAILED',
                target_type='User',
                target_repr=email,
                outcome='FAILED',
                description=f"Failed login attempt for {email}: Invalid credentials",
                request=request
            )
            raise serializers.ValidationError({"detail": "Invalid email or password."})

        if not self.user.is_active or self.user.status != User.Status.ACTIVE:
            fail_inactive(self.user)

        # Check expected role if provided
        expected_role = (
            attrs.get('expected_role') or 
            attrs.get('role') or 
            (self.context.get('request') and self.context.get('request').data.get('expected_role')) or 
            (self.context.get('request') and self.context.get('request').data.get('role'))
        )
        if expected_role:
            exp = expected_role.strip().upper()
            if exp == 'CANDIDATE' and self.user.role != User.Role.CANDIDATE:
                log_audit_event(
                    actor=self.user,
                    actor_email=email,
                    action='LOGIN_FAILED',
                    target_type='User',
                    target_id=self.user.id,
                    target_repr=email,
                    outcome='FAILED',
                    description=f"Failed login attempt for {email}: Role mismatch (expected CANDIDATE, actual {self.user.role})",
                    request=self.context.get('request')
                )
                msg = (
                    "This account is registered as an HR / Recruiter. Please switch to the 'HR / Recruiter' tab to login."
                    if self.user.role == User.Role.HR
                    else "Access denied. Candidate login only."
                )
                raise serializers.ValidationError({"detail": msg})

            elif exp in ['HR', 'RECRUITER'] and self.user.role != User.Role.HR:
                log_audit_event(
                    actor=self.user,
                    actor_email=email,
                    action='LOGIN_FAILED',
                    target_type='User',
                    target_id=self.user.id,
                    target_repr=email,
                    outcome='FAILED',
                    description=f"Failed login attempt for {email}: Role mismatch (expected HR, actual {self.user.role})",
                    request=self.context.get('request')
                )
                msg = (
                    "This account is registered as a Candidate. Please switch to the 'Candidate' tab to login."
                    if self.user.role == User.Role.CANDIDATE
                    else "Access denied. HR / Recruiter login only."
                )
                raise serializers.ValidationError({"detail": msg})

            elif exp in ['ADMIN', 'SUPER_ADMIN', 'ADMIN_PORTAL'] and self.user.role not in [User.Role.ADMIN, User.Role.SUPER_ADMIN]:
                log_audit_event(
                    actor=self.user,
                    actor_email=email,
                    action='LOGIN_FAILED',
                    target_type='User',
                    target_id=self.user.id,
                    target_repr=email,
                    outcome='FAILED',
                    description=f"Failed login attempt for {email}: Role mismatch (expected ADMIN, actual {self.user.role})",
                    request=self.context.get('request')
                )
                raise serializers.ValidationError({"detail": "Access denied. Candidate and HR users must log in at /login."})

        # Second step for accounts with two-factor authentication.
        if two_factor.is_enabled(self.user):
            request = self.context.get('request')
            code = request.data.get('otp') if request else None
            if not code:
                raise serializers.ValidationError({
                    "detail": "Enter the 6-digit code from your authenticator app.",
                    "code": "OTP_REQUIRED",
                })
            problem = two_factor.check_code(self.user, code)
            if problem:
                log_audit_event(
                    actor=self.user,
                    actor_email=email,
                    action='LOGIN_FAILED',
                    target_type='User',
                    target_id=self.user.id,
                    target_repr=email,
                    outcome='FAILED',
                    description=f"Failed login attempt for {email}: wrong two-factor code",
                    request=request
                )
                raise serializers.ValidationError({"detail": problem, "code": "OTP_REQUIRED"})

        update_last_login(None, self.user)
        log_audit_event(
            actor=self.user,
            action='LOGIN_SUCCESS',
            target_type='User',
            target_id=self.user.id,
            target_repr=self.user.email,
            outcome='SUCCESS',
            description=f"User {self.user.email} logged in successfully",
            request=self.context.get('request')
        )

        # Generate tokens
        refresh = self.get_token(self.user)

        user_payload = {
            'id': self.user.id,
            'username': self.user.username,
            'email': self.user.email,
            'first_name': self.user.first_name,
            'last_name': self.user.last_name,
            'role': self.user.role,
            'phone_number': self.user.phone_number,
            'fullName': f"{self.user.first_name} {self.user.last_name}".strip() or self.user.username,
            'status': self.user.status,
        }

        if self.user.role == User.Role.CANDIDATE:
            candidate_profile = getattr(self.user, 'candidate_profile', None)
            user_payload['profile_completed'] = candidate_profile.profile_completed if candidate_profile else False
            user_payload['profile_completion'] = candidate_profile.profile_completion if candidate_profile else 0

        data = {
            'refresh': str(refresh),
            'access': str(refresh.access_token),
            'user': user_payload
        }
        return data


class GoogleLoginSerializer(serializers.Serializer):
    token = serializers.CharField(write_only=True)
    # The tab the person signed in from. Without it (an old page) a new Google user becomes a candidate.
    expected_role = serializers.CharField(write_only=True, required=False, allow_blank=True)

    def validate(self, attrs):
        token = attrs.get('token')
        import urllib.request
        import json
        from decouple import config

        google_client_id = config('GOOGLE_CLIENT_ID', default=None)

        try:
            url = f"https://oauth2.googleapis.com/tokeninfo?id_token={token}"
            req = urllib.request.Request(url)
            with urllib.request.urlopen(req, timeout=5) as response:
                payload = json.loads(response.read().decode('utf-8'))
        except Exception:
            raise serializers.ValidationError({"token": "Invalid Google token."})

        google_id = payload.get('sub')
        email = payload.get('email', '').lower().strip()
        aud = payload.get('aud')

        if not google_id or not email:
            raise serializers.ValidationError({"token": "Invalid Google token payload."})

        if google_client_id and aud != google_client_id:
            raise serializers.ValidationError({"token": "Google client ID mismatch."})

        expected = (attrs.get('expected_role') or '').strip().upper()
        # One Google ID can belong to one account only. A deleted account may still hold it, which would
        # block linking it to the account that replaced it, so let the deleted one go first.
        User.objects.filter(
            status=User.Status.DELETED, provider='GOOGLE', provider_user_id=google_id,
        ).update(provider=None, provider_user_id=None)
        # A deleted account is never the answer, even if it still carries this Google ID.
        live = User.objects.exclude(status=User.Status.DELETED)
        user = live.filter(provider='GOOGLE', provider_user_id=google_id).first()
        if not user:
            user = live.filter(email__iexact=email).first()
            if user:
                if not user.provider:
                    user.provider = 'GOOGLE'
                    user.provider_user_id = google_id
                    user.save(update_fields=['provider', 'provider_user_id', 'updated_at'])
            else:
                # HR, Admin and Super Admin accounts are only made by an Admin. Google may create candidates only.
                if expected in ('HR', 'RECRUITER'):
                    raise serializers.ValidationError({
                        "detail": "No HR / Recruiter account uses this Google email. "
                                  "Please sign in with the email and password your admin gave you."
                    })
                if expected in ('ADMIN', 'SUPER_ADMIN', 'ADMIN_PORTAL'):
                    raise serializers.ValidationError({"detail": "No admin account uses this Google email."})
                # An earlier deleted account may still hold this email; free it for the new one.
                for old in User.objects.filter(email__iexact=email, status=User.Status.DELETED):
                    release_deleted_user_identity(old)
                base_username = email.split('@')[0]
                username = base_username
                counter = 1
                while User.objects.filter(username__iexact=username).exists() or User.objects.filter(email__iexact=username).exists():
                    username = f"{base_username}{counter}"
                    counter += 1

                user = User.objects.create_user(
                    username=username,
                    email=email,
                    role=User.Role.CANDIDATE,
                    provider='GOOGLE',
                    provider_user_id=google_id,
                )

        if not user.is_active or user.status != User.Status.ACTIVE:
            raise serializers.ValidationError({"detail": "User account is inactive or suspended."})

        # Same tab rules as email and password, checked before any sign-in is given.
        if expected == 'CANDIDATE' and user.role != User.Role.CANDIDATE:
            raise serializers.ValidationError({"detail": (
                "This account is registered as an HR / Recruiter. Please switch to the 'HR / Recruiter' tab to login."
                if user.role == User.Role.HR else "Access denied. Candidate login only.")})
        if expected in ('HR', 'RECRUITER') and user.role != User.Role.HR:
            raise serializers.ValidationError({"detail": (
                "This account is registered as a Candidate. Please switch to the 'Candidate' tab to login."
                if user.role == User.Role.CANDIDATE else "Access denied. HR / Recruiter login only.")})
        if expected in ('ADMIN', 'SUPER_ADMIN', 'ADMIN_PORTAL') and user.role not in (User.Role.ADMIN, User.Role.SUPER_ADMIN):
            raise serializers.ValidationError({"detail": "Access denied. Candidate and HR users must log in at /login."})

        if two_factor.is_enabled(user):
            raise serializers.ValidationError({
                "detail": "This account has two-factor authentication on. Sign in with email and password."
            })

        refresh = CustomTokenObtainPairSerializer.get_token(user)

        user_payload = {
            'id': user.id,
            'username': user.username,
            'email': user.email,
            'role': user.role,
            'phone_number': user.phone_number,
            'fullName': f"{user.first_name} {user.last_name}".strip(),
            'status': user.status,
        }

        attrs['tokens'] = {
            'refresh': str(refresh),
            'access': str(refresh.access_token),
            'user': user_payload
        }
        attrs['user'] = user
        return attrs


class UserProfileUpdateSerializer(serializers.ModelSerializer):
    candidate_profile = CandidateProfileSerializer(required=False)
    hr_profile = HRProfileSerializer(required=False)
    
    class Meta:
        model = User
        fields = (
            'id',
            'username',
            'email',
            'first_name',
            'last_name',
            'phone_number',
            'profile_picture',
            'role',
            'candidate_profile',
            'hr_profile'
        )
        read_only_fields = ('id', 'username', 'role')

    def to_representation(self, instance):
        rep = super().to_representation(instance)
        if instance.role == User.Role.CANDIDATE:
            rep.pop('hr_profile', None)
        elif instance.role == User.Role.HR:
            rep.pop('candidate_profile', None)
        else:
            rep.pop('candidate_profile', None)
            rep.pop('hr_profile', None)
        return rep

    def update(self, instance, validated_data):
        candidate_profile_data = validated_data.pop('candidate_profile', None)
        hr_profile_data = validated_data.pop('hr_profile', None)
        
        # Update core User fields
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()
        
        # Update linked Profile fields
        if instance.role == User.Role.CANDIDATE and candidate_profile_data is not None:
            profile, _ = CandidateProfile.objects.get_or_create(user=instance)
            for attr, value in candidate_profile_data.items():
                setattr(profile, attr, value)
            profile.save()
        elif instance.role == User.Role.HR and hr_profile_data is not None:
            profile, _ = HRProfile.objects.get_or_create(user=instance)
            for attr, value in hr_profile_data.items():
                setattr(profile, attr, value)
            profile.save()
            
        return instance



class EmployerProfileSerializer(serializers.ModelSerializer):
    full_name = serializers.SerializerMethodField()
    email = serializers.EmailField(source='user.email', read_only=True)
    user_id = serializers.IntegerField(source='user.id', read_only=True)
    role = serializers.CharField(source='user.role', read_only=True)
    status = serializers.CharField(source='user.status', read_only=True)
    phone_number = serializers.CharField(source='user.phone_number', read_only=True)
    linkedin_url = serializers.SerializerMethodField()
    company_logo = serializers.SerializerMethodField()
    profile_photo = serializers.SerializerMethodField()
    location_details = serializers.SerializerMethodField()
    verification_reason = serializers.SerializerMethodField()

    class Meta:
        model = HRProfile
        fields = (
            'id',
            'user_id',
            'full_name',
            'email',
            'phone_number',
            'role',
            'status',
            'company_name',
            'company_email',
            'company_phone',
            'company_website',
            'linkedin_url',
            'company_address',
            'company_description',
            'company_logo',
            'profile_photo',
            'designation',
            'location',
            'location_details',
            'verification_status',
            'verification_reason',
            'trust_level',
            'created_at',
            'updated_at',
        )
        read_only_fields = ('id', 'user_id', 'email', 'role', 'status', 'verification_status', 'verification_reason', 'trust_level', 'created_at', 'updated_at')

    def validate_company_phone(self, value):
        phone = str(value or '').strip()
        if phone and not PHONE_RE.match(re.sub(r'[\s()\-\.]', '', phone)):
            raise serializers.ValidationError("Enter a valid company phone number (10 to 15 digits).")
        return phone

    def get_verification_reason(self, obj):
        # Why the reviewer rejected or suspended the company, so the employer knows what to fix.
        if str(obj.verification_status or '').upper() not in ('REJECTED', 'SUSPENDED'):
            return ''
        row = (
            obj.verifications.filter(verification_status=obj.verification_status)
            .exclude(rejection_reason__isnull=True).exclude(rejection_reason='')
            .order_by('-reviewed_at', '-id').first()
        )
        return row.rejection_reason if row else ''

    def get_location_details(self, obj):
        loc = getattr(obj, 'location', None)
        if not loc:
            return None
        parts = {'state': '', 'district': '', 'city': '', 'locality': ''}
        chain = []
        curr = loc
        seen = set()
        while curr and curr.id not in seen:
            seen.add(curr.id)
            chain.append(curr.name)
            ltype = str(curr.location_type or '').upper()
            if ltype == 'STATE':
                parts['state'] = curr.name
            elif ltype == 'DISTRICT':
                parts['district'] = curr.name
            elif ltype == 'CITY':
                parts['city'] = curr.name
            elif ltype == 'LOCALITY':
                parts['locality'] = curr.name
            curr = curr.parent
        return {
            'id': loc.id,
            'name': loc.name,
            'full_path': ', '.join(chain),
            **parts,
        }

    def get_full_name(self, obj):
        return f"{obj.user.first_name} {obj.user.last_name}".strip() or obj.user.username

    def get_linkedin_url(self, obj):
        if isinstance(getattr(obj, 'extra_data', None), dict):
            return obj.extra_data.get('linkedin_url') or ''
        return ''

    def get_company_logo(self, obj):
        return resolve_user_photo(getattr(obj, 'user', None), self.context.get('request')) or getattr(obj, 'company_logo', None)

    def get_profile_photo(self, obj):
        return self.get_company_logo(obj)


class PasswordResetRequestSerializer(serializers.Serializer):
    email = serializers.EmailField()

    def validate_email(self, value):
        return value.lower().strip()


class PasswordResetConfirmSerializer(serializers.Serializer):
    uid = serializers.CharField()
    token = serializers.CharField()
    password = serializers.CharField(write_only=True, style={'input_type': 'password'})
    confirm_password = serializers.CharField(write_only=True, required=False, allow_blank=True, style={'input_type': 'password'})
    confirmPassword = serializers.CharField(write_only=True, required=False, allow_blank=True, style={'input_type': 'password'})

    def validate(self, attrs):
        password = attrs.get('password')
        confirm_password = attrs.get('confirmPassword') or attrs.get('confirm_password')

        if confirm_password and password != confirm_password:
            raise serializers.ValidationError({"confirm_password": "Passwords do not match."})

        return attrs



class LocationSerializer(serializers.ModelSerializer):
    full_path = serializers.CharField(source='get_full_path', read_only=True)
    state = serializers.CharField(source='get_state', read_only=True)
    district = serializers.CharField(source='get_district', read_only=True)
    active_jobs = serializers.SerializerMethodField()
    candidates_count = serializers.SerializerMethodField()

    class Meta:
        model = Location
        fields = (
            'id',
            'name',
            'location_type',
            'parent',
            'is_active',
            'full_path',
            'state',
            'district',
            'active_jobs',
            'candidates_count',
            'created_at',
            'updated_at',
        )
        read_only_fields = ('id', 'full_path', 'state', 'district', 'active_jobs', 'candidates_count', 'created_at', 'updated_at')

    def get_active_jobs(self, obj):
        active_jobs_map = self.context.get('active_jobs_map')
        if active_jobs_map is not None:
            return active_jobs_map.get(obj.id, 0)
        return 0

    def get_candidates_count(self, obj):
        candidates_count_map = self.context.get('candidates_count_map')
        if candidates_count_map is not None:
            return candidates_count_map.get(obj.id, 0)
        return 0

    def validate(self, attrs):
        location_type = attrs.get('location_type')
        parent = attrs.get('parent')

        if location_type == Location.LocationType.STATE:
            if parent is not None:
                raise serializers.ValidationError({"parent": "State location level cannot have a parent."})
        elif location_type == Location.LocationType.DISTRICT:
            if not parent or parent.location_type not in [Location.LocationType.STATE, Location.LocationType.STATE_DISTRICT]:
                raise serializers.ValidationError({"parent": "District parent must be a State."})
        elif location_type == Location.LocationType.CITY:
            if not parent or parent.location_type not in [Location.LocationType.DISTRICT, Location.LocationType.STATE_DISTRICT]:
                raise serializers.ValidationError({"parent": "City / Town parent must be a District."})
        elif location_type == Location.LocationType.LOCALITY:
            if not parent or parent.location_type != Location.LocationType.CITY:
                raise serializers.ValidationError({"parent": "Locality parent must be a City / Town."})

        return attrs


class CandidateUserSerializer(serializers.ModelSerializer):
    full_name = serializers.SerializerMethodField()
    name = serializers.SerializerMethodField()
    headline = serializers.SerializerMethodField()
    location = serializers.SerializerMethodField()
    gender = serializers.CharField(source='candidate_profile.gender', read_only=True)
    date_of_birth = serializers.CharField(source='candidate_profile.dob', read_only=True)
    profile_photo = serializers.SerializerMethodField()
    profile_completion = serializers.SerializerMethodField()
    applications = serializers.SerializerMethodField()
    last_active = serializers.SerializerMethodField()
    expected_salary_min = serializers.DecimalField(source='candidate_profile.expected_salary_min', max_digits=12, decimal_places=2, read_only=True)
    expected_salary_max = serializers.DecimalField(source='candidate_profile.expected_salary_max', max_digits=12, decimal_places=2, read_only=True)
    preferred_job_type = serializers.SerializerMethodField()
    job_preference = serializers.SerializerMethodField()
    skills = serializers.SerializerMethodField()
    experiences = serializers.SerializerMethodField()
    educations = serializers.SerializerMethodField()
    certifications = serializers.SerializerMethodField()
    links = serializers.SerializerMethodField()
    resumes = serializers.SerializerMethodField()
    bio = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = (
            'id',
            'username',
            'email',
            'phone_number',
            'role',
            'status',
            'full_name',
            'name',
            'headline',
            'location',
            'skills',
            'gender',
            'date_of_birth',
            'profile_photo',
            'profile_completion',
            'applications',
            'last_active',
            'expected_salary_min',
            'expected_salary_max',
            'preferred_job_type',
            'job_preference',
            'experiences',
            'educations',
            'certifications',
            'links',
            'resumes',
            'bio',
            'created_at',
            'updated_at',
        )

    def get_full_name(self, obj):
        if hasattr(obj, 'candidate_profile') and obj.candidate_profile and obj.candidate_profile.full_name:
            return obj.candidate_profile.full_name
        name = f"{obj.first_name} {obj.last_name}".strip()
        return name if name else obj.username

    def get_name(self, obj):
        return self.get_full_name(obj)

    def get_headline(self, obj):
        if hasattr(obj, 'candidate_profile') and obj.candidate_profile:
            cp = obj.candidate_profile
            extra = cp.extra_data or {}
            headline = extra.get('headline') or cp.degree or getattr(cp, 'headline', '') or getattr(cp, 'designation', '')
            if headline:
                return str(headline).strip()
        return ""

    def get_job_preference(self, obj):
        if hasattr(obj, 'candidate_profile') and obj.candidate_profile:
            cp = obj.candidate_profile
            extra = cp.extra_data or {}
            job_type = cp.preferred_job_type or extra.get('jobPreference') or extra.get('preferredJobType') or ''
            work_mode = ""
            if cp.preferred_work_mode:
                work_mode = getattr(cp.preferred_work_mode, 'name', '')
            if not work_mode:
                work_mode = extra.get('preferredWorkMode') or ''
            
            parts = [p.strip() for p in [job_type, work_mode] if p and str(p).strip()]
            if parts:
                return " • ".join(parts)
            if extra.get('expectedSalary'):
                return f"Expected: {extra.get('expectedSalary')}"
        return "Not specified"

    def get_preferred_job_type(self, obj):
        return self.get_job_preference(obj)

    def get_profile_photo(self, obj):
        return resolve_user_photo(obj, self.context.get('request'))

    def get_location(self, obj):
        if hasattr(obj, 'candidate_profile') and obj.candidate_profile:
            cp = obj.candidate_profile
            if cp.location:
                return LocationSerializer(cp.location).data
            state = cp.state or ''
            city = cp.city or ''
            district = getattr(cp, 'district', '') or ''
            address = cp.address or ''
            display_name = ', '.join(part for part in (city, state) if part) or address
            if not display_name and not state and not city:
                return None
            return {
                'name': display_name or state or city,
                'city': city,
                'district': district,
                'state': state,
                'full_path': display_name or state or city
            }
        return None

    def get_skills(self, obj):
        if hasattr(obj, 'candidate_profile') and obj.candidate_profile:
            cp = obj.candidate_profile
            # Check candidate_skills relation
            if hasattr(cp, 'candidate_skills'):
                names = [cs.skill.name for cs in cp.candidate_skills.all() if hasattr(cs, 'skill') and cs.skill]
                if names:
                    return names
            # Check extra_data
            extra = cp.extra_data or {}
            skills_list = []
            if extra.get('skills') and isinstance(extra.get('skills'), list):
                skills_list.extend(extra.get('skills'))
            if extra.get('programmingLanguages') and isinstance(extra.get('programmingLanguages'), list):
                skills_list.extend(extra.get('programmingLanguages'))
            if extra.get('technologies') and isinstance(extra.get('technologies'), list):
                skills_list.extend(extra.get('technologies'))
            if skills_list:
                return list(dict.fromkeys(skills_list))
        return []

    def get_experiences(self, obj):
        if hasattr(obj, 'candidate_profile') and obj.candidate_profile:
            cp = obj.candidate_profile
            try:
                db_experiences = list(cp.experiences.all().order_by('-start_date', '-id'))
            except Exception:
                db_experiences = []
            formatted_experiences = []
            for exp in db_experiences:
                start_yr = exp.start_date.strftime('%b %Y') if exp.start_date else ''
                end_yr = 'Present' if exp.is_current else (exp.end_date.strftime('%b %Y') if exp.end_date else '')
                period_str = f"{start_yr} - {end_yr}".strip(' -')
                formatted_experiences.append({
                    "id": exp.id,
                    "roleTitle": exp.designation or exp.job_title or "",
                    "companyName": exp.company or exp.company_name or "",
                    "period": period_str or "",
                    "location": exp.experience_type or "",
                    "description": exp.description or ""
                })
            if not formatted_experiences and 'experiences' in (cp.extra_data or {}):
                formatted_experiences = (cp.extra_data or {}).get('experiences') or []
            return formatted_experiences
        return []

    def get_educations(self, obj):
        if hasattr(obj, 'candidate_profile') and obj.candidate_profile:
            cp = obj.candidate_profile
            try:
                db_educations = list(cp.educations.all().order_by('-graduation_year', '-id'))
            except Exception:
                db_educations = []
            formatted_education = []
            typed_periods = {e.get('id'): e.get('period') for e in ((cp.extra_data or {}).get('education') or []) if isinstance(e, dict)}
            for edu in db_educations:
                yr = typed_periods.get(edu.id) or edu.graduation_year or edu.year_completed or ''
                formatted_education.append({
                    "id": edu.id,
                    "degree": edu.degree or "",
                    "institution": edu.college or edu.institution or "",
                    "period": f"{yr}" if yr else ""
                })
            if not formatted_education and 'education' in (cp.extra_data or {}):
                formatted_education = (cp.extra_data or {}).get('education') or []
            return formatted_education
        return []

    def get_certifications(self, obj):
        if hasattr(obj, 'candidate_profile') and obj.candidate_profile:
            cp = obj.candidate_profile
            certs = (cp.extra_data or {}).get('certifications') or []
            formatted_certs = []
            for c in certs:
                if isinstance(c, dict):
                    formatted_certs.append(c)
                elif isinstance(c, str) and c.strip():
                    formatted_certs.append({"name": c.strip()})
            return formatted_certs
        return []

    def get_links(self, obj):
        if hasattr(obj, 'candidate_profile') and obj.candidate_profile:
            cp = obj.candidate_profile
            return (cp.extra_data or {}).get('links') or {
                "github": "",
                "linkedin": "",
                "portfolio": "",
                "expectedSalary": ""
            }
        return {"github": "", "linkedin": "", "portfolio": "", "expectedSalary": ""}

    def get_resumes(self, obj):
        if hasattr(obj, 'candidate_profile') and obj.candidate_profile:
            cp = obj.candidate_profile
            request = self.context.get('request')
            resume_list = []
            try:
                db_resumes = list(cp.resumes.all().order_by('-is_default', '-created_at'))
            except Exception:
                db_resumes = []
            for r in db_resumes:
                file_url = ''
                if r.pk and (r.file_data or r.file_path):
                    file_url = resume_file_url(r, request)
                elif r.file_url:
                    file_url = r.file_url
                resume_list.append({
                    "id": r.id,
                    "file_name": r.file_name or "Resume",
                    "file_url": file_url,
                    "is_default": r.is_default,
                    "uploaded_at": r.uploaded_at.strftime("%b %d, %Y") if r.uploaded_at else ""
                })
            return resume_list
        return []

    def get_bio(self, obj):
        if hasattr(obj, 'candidate_profile') and obj.candidate_profile:
            cp = obj.candidate_profile
            return cp.address or (cp.extra_data or {}).get('summary') or ''
        return ''

    def get_profile_completion(self, obj):
        # Calculated from the candidate's real profile data (never a stored default)
        cp = getattr(obj, 'candidate_profile', None)
        if not cp:
            return 0
        from ..services.profile_completion import calculate_candidate_profile_completion
        return calculate_candidate_profile_completion(cp, obj)

    def get_applications(self, obj):
        if hasattr(obj, 'candidate_profile') and obj.candidate_profile:
            return Application.objects.filter(candidate=obj.candidate_profile).count()
        return 0

    def get_last_active(self, obj):
        dt = obj.last_login or obj.updated_at or obj.created_at
        if dt:
            return dt.strftime("%b %d, %Y")
        return "Active"


class EmployerUserSerializer(serializers.ModelSerializer):
    full_name = serializers.SerializerMethodField()
    name = serializers.SerializerMethodField()
    company_name = serializers.CharField(source='hr_profile.company_name', read_only=True)
    company_email = serializers.CharField(source='hr_profile.company_email', read_only=True)
    company_phone = serializers.CharField(source='hr_profile.company_phone', read_only=True)
    company_website = serializers.CharField(source='hr_profile.company_website', read_only=True)
    linkedin_url = serializers.SerializerMethodField()
    company_address = serializers.CharField(source='hr_profile.company_address', read_only=True)
    company_description = serializers.CharField(source='hr_profile.company_description', read_only=True)
    company_logo = serializers.SerializerMethodField()
    profile_photo = serializers.SerializerMethodField()
    designation = serializers.CharField(source='hr_profile.designation', read_only=True)
    industry = serializers.SerializerMethodField()
    company_type = serializers.SerializerMethodField()
    verification_status = serializers.CharField(source='hr_profile.verification_status', read_only=True)
    trust_level = serializers.CharField(source='hr_profile.trust_level', read_only=True)
    location = LocationSerializer(source='hr_profile.location', read_only=True)

    deletion_request = serializers.SerializerMethodField()

    def get_deletion_request(self, obj):
        latest = next(iter(obj.deletion_requests.all()), None)
        if not latest or latest.status not in ('PENDING', 'REJECTED'):
            return None
        return {
            'id': latest.id, 'status': latest.status, 'reason': latest.reason,
            'note': latest.decision_note, 'created_at': latest.created_at,
        }

    class Meta:
        model = User
        fields = (
            'deletion_request',
            'id',
            'username',
            'email',
            'phone_number',
            'role',
            'status',
            'full_name',
            'name',
            'company_name',
            'company_email',
            'company_phone',
            'company_website',
            'linkedin_url',
            'company_address',
            'company_description',
            'company_logo',
            'profile_photo',
            'designation',
            'industry',
            'company_type',
            'verification_status',
            'trust_level',
            'location',
            'created_at',
            'updated_at',
        )

    def get_company_logo(self, obj):
        return resolve_user_photo(obj, self.context.get('request'))

    def get_linkedin_url(self, obj):
        hr = getattr(obj, 'hr_profile', None)
        if hr and isinstance(getattr(hr, 'extra_data', None), dict):
            return hr.extra_data.get('linkedin_url') or ''
        return ''

    def _extra_text(self, obj, key):
        hr = getattr(obj, 'hr_profile', None)
        if hr and isinstance(getattr(hr, 'extra_data', None), dict):
            return hr.extra_data.get(key) or ''
        return ''

    def get_industry(self, obj):
        return self._extra_text(obj, 'industry')

    def get_company_type(self, obj):
        return self._extra_text(obj, 'company_type')

    def get_profile_photo(self, obj):
        return resolve_user_photo(obj, self.context.get('request'))

    def get_full_name(self, obj):
        name = f"{obj.first_name} {obj.last_name}".strip()
        return name if name else obj.username

    def get_name(self, obj):
        return self.get_full_name(obj)


class AuditEventSerializer(serializers.ModelSerializer):
    actor_name = serializers.SerializerMethodField()

    class Meta:
        model = AuditEvent
        fields = (
            'id',
            'timestamp',
            'actor',
            'actor_email',
            'actor_name',
            'action',
            'target_type',
            'target_id',
            'target_repr',
            'outcome',
            'description',
            'ip_address',
        )

    def get_actor_name(self, obj):
        if obj.actor:
            name = f"{obj.actor.first_name} {obj.actor.last_name}".strip()
            return name if name else obj.actor.username
        return obj.actor_email or "System / Anonymous"


class PrivilegedUserAccessReviewSerializer(serializers.ModelSerializer):
    name = serializers.SerializerMethodField()
    created_by_info = serializers.SerializerMethodField()
    roles_assigned = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = (
            'id',
            'username',
            'email',
            'name',
            'role',
            'status',
            'is_active',
            'is_superuser',
            'created_at',
            'created_by_info',
            'roles_assigned',
        )

    def get_name(self, obj):
        name = f"{obj.first_name} {obj.last_name}".strip()
        return name if name else obj.username

    def get_created_by_info(self, obj):
        if obj.created_by:
            name = f"{obj.created_by.first_name} {obj.created_by.last_name}".strip() or obj.created_by.username
            return {'id': obj.created_by.id, 'email': obj.created_by.email, 'name': name}
        # Fallback to searching AuditEvent for USER_CREATE target_id
        event = AuditEvent.objects.filter(action='USER_CREATE', target_type='User', target_id=str(obj.id)).first()
        if event and event.actor:
            name = f"{event.actor.first_name} {event.actor.last_name}".strip() or event.actor.username
            return {'id': event.actor.id, 'email': event.actor.email, 'name': name}
        elif event and event.actor_email:
            return {'id': None, 'email': event.actor_email, 'name': event.actor_email}
        return None

    def get_roles_assigned(self, obj):
        return list(obj.user_roles.values_list('role__name', flat=True))


class EmployerVerificationHistorySerializer(serializers.ModelSerializer):
    reviewed_by_name = serializers.SerializerMethodField()
    reviewed_by_email = serializers.SerializerMethodField()

    class Meta:
        model = EmployerVerification
        fields = (
            'id',
            'verification_status',
            'submitted_at',
            'reviewed_at',
            'reviewed_by',
            'reviewed_by_name',
            'reviewed_by_email',
            'rejection_reason',
            'notes',
        )

    def get_reviewed_by_name(self, obj):
        if obj.reviewed_by:
            return f"{obj.reviewed_by.first_name} {obj.reviewed_by.last_name}".strip() or obj.reviewed_by.username
        return None

    def get_reviewed_by_email(self, obj):
        return obj.reviewed_by.email if obj.reviewed_by else None


class EmployerVerificationQueueSerializer(serializers.ModelSerializer):
    employer_id = serializers.IntegerField(source='id')
    user_id = serializers.IntegerField(source='user.id')
    company_name = serializers.CharField()
    employer_name = serializers.SerializerMethodField()
    email = serializers.EmailField(source='user.email')
    phone = serializers.SerializerMethodField()
    account_status = serializers.CharField(source='user.status')
    location_details = serializers.SerializerMethodField()
    is_profile_complete = serializers.SerializerMethodField()
    trust_info = serializers.SerializerMethodField()
    latest_verification = serializers.SerializerMethodField()
    verification_history = serializers.SerializerMethodField()
    company_logo = serializers.SerializerMethodField()
    linkedin_url = serializers.SerializerMethodField()

    class Meta:
        model = HRProfile
        fields = (
            'employer_id',
            'user_id',
            'company_name',
            'employer_name',
            'email',
            'phone',
            'company_phone',
            'company_website',
            'linkedin_url',
            'company_address',
            'company_description',
            'company_logo',
            'designation',
            'verification_status',
            'account_status',
            'location',
            'location_details',
            'is_profile_complete',
            'trust_info',
            'latest_verification',
            'verification_history',
            'created_at',
            'updated_at',
        )

    def get_employer_name(self, obj):
        return f"{obj.user.first_name} {obj.user.last_name}".strip() or obj.user.username

    def get_phone(self, obj):
        return obj.company_phone or obj.phone or obj.user.phone_number

    def get_company_logo(self, obj):
        return resolve_user_photo(getattr(obj, 'user', None), self.context.get('request'))

    def get_linkedin_url(self, obj):
        if isinstance(getattr(obj, 'extra_data', None), dict):
            return obj.extra_data.get('linkedin_url') or ''
        return ''

    def get_is_profile_complete(self, obj):
        return obj.is_profile_complete()

    def get_location_details(self, obj):
        if obj.location:
            return {
                'id': obj.location.id,
                'name': obj.location.name,
                'full_path': obj.location.get_full_path(),
                'state': obj.location.get_state(),
                'district': obj.location.get_district(),
            }
        return None

    def get_trust_info(self, obj):
        if hasattr(obj, 'trust') and obj.trust:
            return {
                'trust_level': obj.trust.trust_level,
                'jobs_posted': obj.trust.jobs_posted,
                'jobs_approved': obj.trust.jobs_approved,
                'jobs_rejected': obj.trust.jobs_rejected,
                'trust_score': obj.trust.trust_score,
                'is_trusted': obj.trust.is_trusted,
            }
        return {'trust_level': 'NEW', 'is_trusted': False, 'trust_score': 0}

    def get_latest_verification(self, obj):
        latest = obj.verifications.order_by('-submitted_at', '-id').first()
        if latest:
            return EmployerVerificationHistorySerializer(latest).data
        return None

    def get_verification_history(self, obj):
        verifications = obj.verifications.order_by('-submitted_at', '-id')
        return EmployerVerificationHistorySerializer(verifications, many=True).data


class JobReviewHistorySerializer(serializers.ModelSerializer):
    reviewer_name = serializers.SerializerMethodField()
    reviewer_email = serializers.SerializerMethodField()

    class Meta:
        model = JobReview
        fields = (
            'id',
            'action',
            'reason',
            'notes',
            'reviewer',
            'reviewer_name',
            'reviewer_email',
            'created_at',
        )

    def get_reviewer_name(self, obj):
        if obj.reviewer:
            return f"{obj.reviewer.first_name} {obj.reviewer.last_name}".strip() or obj.reviewer.username
        return None

    def get_reviewer_email(self, obj):
        return obj.reviewer.email if obj.reviewer else None


class JobReviewQueueSerializer(serializers.ModelSerializer):
    employer = serializers.SerializerMethodField()
    category_info = serializers.SerializerMethodField()
    work_mode_info = serializers.SerializerMethodField()
    locations = serializers.SerializerMethodField()
    skills = serializers.SerializerMethodField()
    review_history = serializers.SerializerMethodField()
    latest_review = serializers.SerializerMethodField()
    auto_published = serializers.SerializerMethodField()

    class Meta:
        model = Job
        fields = (
            'id',
            'title',
            'description',
            'responsibilities',
            'requirements',
            'education_requirement',
            'experience_min',
            'experience_max',
            'experience_required',
            'salary_min',
            'salary_max',
            'salary_period',
            'status',
            'application_type',
            'application_deadline',
            'published_at',
            'closed_at',
            'created_at',
            'updated_at',
            'employer',
            'category',
            'category_info',
            'work_mode',
            'work_mode_info',
            'locations',
            'skills',
            'screening_questions',
            'review_history',
            'latest_review',
            'auto_published',
        )

    def get_employer(self, obj):
        hr = obj.hr
        if not hr:
            return None
        trust_level = hr.trust.trust_level if hasattr(hr, 'trust') and hr.trust else 'NEW'
        is_trusted = hr.trust.is_trusted if hasattr(hr, 'trust') and hr.trust else False
        return {
            'employer_id': hr.id,
            'user_id': hr.user.id,
            'company_name': hr.company_name or f"Company #{hr.id}",
            'company_logo': resolve_user_photo(getattr(hr, 'user', None), self.context.get('request')) or hr.company_logo,
            'contact_name': f"{hr.user.first_name} {hr.user.last_name}".strip() or hr.user.username,
            'email': hr.user.email,
            'verification_status': hr.verification_status,
            'account_status': hr.user.status,
            'trust_level': trust_level,
            'is_trusted': is_trusted,
        }

    def get_category_info(self, obj):
        if obj.category:
            return {
                'id': obj.category.id,
                'name': obj.category.name,
                'parent_id': obj.category.parent.id if obj.category.parent else None,
                'parent_name': obj.category.parent.name if obj.category.parent else None,
            }
        return None

    def get_work_mode_info(self, obj):
        if obj.work_mode:
            return {
                'id': obj.work_mode.id,
                'name': obj.work_mode.name,
            }
        return None

    def get_locations(self, obj):
        locs = []
        for jl in obj.job_locations.select_related('location', 'location__parent', 'location__parent__parent').all():
            loc = jl.location
            locs.append({
                'id': loc.id,
                'name': loc.name,
                'location_type': loc.location_type,
                'full_path': loc.get_full_path(),
                'state': loc.get_state(),
                'district': loc.get_district(),
            })
        return locs

    def get_skills(self, obj):
        skills_list = []
        for js in obj.job_skills.select_related('skill').all():
            skills_list.append({
                'id': js.skill.id,
                'name': js.skill.name,
                'is_required': js.is_required,
            })
        return skills_list

    def get_review_history(self, obj):
        reviews = obj.reviews.order_by('-created_at', '-id')
        return JobReviewHistorySerializer(reviews, many=True).data

    def get_auto_published(self, obj):
        """Live without a Super Admin approval: a trusted employer's job."""
        if obj.status != Job.Status.PUBLISHED:
            return False
        return not any(r.action == 'APPROVED' for r in obj.reviews.all())

    def get_latest_review(self, obj):
        latest = obj.reviews.order_by('-created_at', '-id').first()
        if latest:
            return JobReviewHistorySerializer(latest).data
        return None


class NotificationSerializer(serializers.ModelSerializer):
    formatted_time = serializers.SerializerMethodField()
    recipient_email = serializers.CharField(source='user.email', read_only=True)
    recipient_name = serializers.SerializerMethodField()
    recipient_role = serializers.CharField(source='user.role', read_only=True)

    class Meta:
        model = Notification
        fields = (
            'id',
            'user_id',
            'recipient_email',
            'recipient_name',
            'recipient_role',
            'notification_type',
            'title',
            'message',
            'reference_type',
            'reference_id',
            'is_read',
            'created_at',
            'formatted_time',
        )
        read_only_fields = ('id', 'user_id', 'created_at')

    def get_recipient_name(self, obj):
        if not obj.user:
            return 'User'
        return f"{obj.user.first_name} {obj.user.last_name}".strip() or obj.user.username

    def get_formatted_time(self, obj):
        if not obj.created_at:
            return 'Just now'
        now = timezone.now()
        diff = now - obj.created_at
        if diff.total_seconds() < 60:
            return 'Just now'
        elif diff.total_seconds() < 3600:
            mins = int(diff.total_seconds() // 60)
            return f'{mins} min{"s" if mins > 1 else ""} ago'
        elif diff.total_seconds() < 86400:
            hours = int(diff.total_seconds() // 3600)
            return f'{hours} hour{"s" if hours > 1 else ""} ago'
        else:
            days = int(diff.total_seconds() // 86400)
            return f'{days} day{"s" if days > 1 else ""} ago'


class JobReportSerializer(serializers.ModelSerializer):
    job_id = serializers.IntegerField(source='job.id', read_only=True)
    job_title = serializers.CharField(source='job.title', read_only=True)
    company_name = serializers.SerializerMethodField()
    job_status = serializers.CharField(source='job.status', read_only=True)
    job_locations = serializers.SerializerMethodField()
    reported_by_name = serializers.SerializerMethodField()
    reported_by_email = serializers.CharField(source='reported_by.email', read_only=True)
    reviewed_by_name = serializers.SerializerMethodField()
    reviewed_by_email = serializers.CharField(source='reviewed_by.email', read_only=True)
    reason_display = serializers.CharField(source='reason', read_only=True)
    job_details = serializers.SerializerMethodField()
    reporter_details = serializers.SerializerMethodField()
    reviewer_details = serializers.SerializerMethodField()

    class Meta:
        model = JobReport
        fields = (
            'id',
            'job',
            'job_id',
            'job_title',
            'company_name',
            'job_status',
            'job_locations',
            'job_details',
            'reported_by',
            'reported_by_name',
            'reported_by_email',
            'reporter_details',
            'reason',
            'reason_display',
            'description',
            'status',
            'reviewed_by',
            'reviewed_by_name',
            'reviewed_by_email',
            'reviewer_details',
            'reviewed_at',
            'notes',
            'created_at',
        )
        read_only_fields = ('id', 'reported_by', 'reviewed_by', 'reviewed_at', 'created_at')

    def get_company_name(self, obj):
        if obj.job and obj.job.hr:
            return obj.job.hr.company_name or 'Unknown Company'
        return 'Unknown Company'

    def get_job_locations(self, obj):
        if not obj.job:
            return []
        locs = []
        for jl in obj.job.job_locations.select_related('location').all():
            locs.append({
                'id': jl.location.id,
                'name': jl.location.name,
                'full_path': jl.location.get_full_path(),
                'state': jl.location.get_state(),
                'district': jl.location.get_district(),
                'formatted': jl.location.get_full_path(),
            })
        return locs

    def get_reported_by_name(self, obj):
        if not obj.reported_by:
            return 'Candidate User'
        u = obj.reported_by
        return f"{u.first_name} {u.last_name}".strip() or u.username

    def get_reviewed_by_name(self, obj):
        if not obj.reviewed_by:
            return None
        u = obj.reviewed_by
        return f"{u.first_name} {u.last_name}".strip() or u.username

    def get_job_details(self, obj):
        if not obj.job:
            return None
        j = obj.job
        hr = j.hr
        locs = []
        for jl in j.job_locations.select_related('location').all():
            locs.append({
                'id': jl.location.id,
                'name': jl.location.name,
                'full_path': jl.location.get_full_path(),
                'state': jl.location.get_state(),
                'district': jl.location.get_district(),
            })
        return {
            'id': j.id,
            'title': j.title,
            'status': j.status,
            'company_name': hr.company_name if hr else 'Unknown',
            'employer_id': hr.id if hr else None,
            'employer_email': hr.user.email if hr and hr.user else None,
            'employer_verification_status': hr.verification_status if hr else None,
            'category_name': j.category.name if j.category else None,
            'work_mode_name': j.work_mode.name if j.work_mode else None,
            'locations': locs,
        }

    def get_reporter_details(self, obj):
        if not obj.reported_by:
            return None
        u = obj.reported_by
        name = f"{u.first_name} {u.last_name}".strip() or u.username
        return {
            'id': u.id,
            'username': u.username,
            'email': u.email,
            'name': name,
            'role': u.role,
        }

    def get_reviewer_details(self, obj):
        if not obj.reviewed_by:
            return None
        u = obj.reviewed_by
        name = f"{u.first_name} {u.last_name}".strip() or u.username
        return {
            'id': u.id,
            'username': u.username,
            'email': u.email,
            'name': name,
        }


# ==========================================
# CANDIDATE PORTAL SERIALIZERS
# ==========================================

class CandidateJobSerializer(serializers.ModelSerializer):
    company_name = serializers.SerializerMethodField()
    company_logo = serializers.SerializerMethodField()
    company_initials = serializers.SerializerMethodField()
    company_profile = serializers.SerializerMethodField()
    category_name = serializers.SerializerMethodField()
    industry_id = serializers.SerializerMethodField()
    industry_name = serializers.SerializerMethodField()
    department_id = serializers.SerializerMethodField()
    department_name = serializers.SerializerMethodField()
    work_mode_name = serializers.SerializerMethodField()
    location_name = serializers.SerializerMethodField()
    locations = serializers.SerializerMethodField()
    skills = serializers.SerializerMethodField()
    is_saved = serializers.SerializerMethodField()
    is_applied = serializers.SerializerMethodField()
    is_expired = serializers.SerializerMethodField()
    match = serializers.SerializerMethodField()
    interest_match = serializers.SerializerMethodField()
    openings = serializers.SerializerMethodField()
    benefits = serializers.SerializerMethodField()

    class Meta:
        model = Job
        fields = (
            'id',
            'title',
            'status',
            'employment_type',
            'openings',
            'benefits',
            'hide_salary',
            'company_name',
            'company_logo',
            'company_initials',
            'company_profile',
            'category',
            'category_name',
            'industry_id',
            'industry_name',
            'department_id',
            'department_name',
            'work_mode',
            'work_mode_name',
            'location_name',
            'locations',
            'skills',
            'salary_min',
            'salary_max',
            'salary_period',
            'experience_min',
            'experience_max',
            'education_requirement',
            'application_type',
            'application_deadline',
            'description',
            'responsibilities',
            'is_saved',
            'is_applied',
            'is_expired',
            'match',
            'interest_match',
            'published_at',
            'created_at',
        )

    def get_openings(self, obj):
        from .offers import job_openings
        return job_openings(obj)

    def get_benefits(self, obj):
        """The perks the employer ticked. They are kept as bullet lines in the requirements text."""
        text = obj.requirements or ''
        if not text.startswith('Benefits & Perks:'):
            return []
        lines = []
        for line in text.split('\n\n')[0].splitlines()[1:]:
            if line.startswith('•') and line.lstrip('• ').strip():
                lines.append(line.lstrip('• ').strip())
        return lines

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if instance.hide_salary:
            data['salary_min'] = None
            data['salary_max'] = None
            data['salary_period'] = None
        return data

    def get_interest_match(self, obj):
        """'specialization' or 'industry' when the job fits what the candidate picked at onboarding."""
        interests = self.context.get('interests')
        if not interests:
            return None
        from ..services.job_interest import interest_match
        return interest_match(obj, interests)

    def get_match(self, obj):
        """How the viewer's resume fits this job. Only when the view asks for it (with_match)."""
        if not self.context.get('with_match'):
            return None
        request = self.context.get('request')
        from ..services.job_match import match_for
        return match_for(
            obj, getattr(request, 'user', None), self.context.setdefault('match_state', {}),
            self.context.get('resume_id'),
        )

    def get_company_name(self, obj):
        return obj.hr.company_name if (obj.hr and obj.hr.company_name) else 'Employer'

    def get_company_logo(self, obj):
        if not obj.hr:
            return None
        req = self.context.get('request') if hasattr(self, 'context') else None
        if hasattr(obj.hr, 'user') and obj.hr.user:
            resolved_user_logo = resolve_user_photo(obj.hr.user, req)
            if resolved_user_logo:
                return resolved_user_logo
        logo = getattr(obj.hr, 'company_logo', None)
        if not logo:
            return None
        return _normalize_photo_url(logo, req)

    def get_company_initials(self, obj):
        c_name = self.get_company_name(obj)
        return c_name[0].upper() if c_name else 'E'

    def get_company_profile(self, obj):
        hr = getattr(obj, 'hr', None)
        if not hr:
            return None
        loc_str = ''
        if hr.location:
            try:
                parts = []
                curr = hr.location
                seen = set()
                while curr and curr.id not in seen:
                    seen.add(curr.id)
                    if curr.name:
                        parts.append(curr.name)
                    curr = curr.parent
                loc_str = ', '.join(parts)
            except Exception:
                loc_str = getattr(hr.location, 'name', '') or ''
        if not loc_str:
            loc_str = hr.company_address or ''
        extra = hr.extra_data if isinstance(hr.extra_data, dict) else {}
        verification_status = str(getattr(hr, 'verification_status', '') or 'PENDING').upper()
        return {
            'id': hr.id,
            'company_name': self.get_company_name(obj),
            'company_logo': self.get_company_logo(obj),
            'company_initials': self.get_company_initials(obj),
            'description': hr.company_description or '',
            'website': hr.company_website or '',
            'email': hr.company_email or '',
            'phone': hr.company_phone or '',
            'location': loc_str,
            'industry': extra.get('industry') or '',
            'verification_status': verification_status,
            'is_verified': verification_status == 'APPROVED',
            'trust_level': str(getattr(hr, 'trust_level', '') or 'NEW').upper(),
        }

    def get_category_name(self, obj):
        return obj.category.name if obj.category else None

    def get_industry_id(self, obj):
        if not obj.category:
            return None
        return obj.category.parent.id if obj.category.parent else obj.category.id

    def get_industry_name(self, obj):
        if not obj.category:
            return None
        return obj.category.parent.name if obj.category.parent else obj.category.name

    def get_department_id(self, obj):
        if not obj.category:
            return None
        return obj.category.id if obj.category.parent else None

    def get_department_name(self, obj):
        if not obj.category:
            return None
        return obj.category.name if obj.category.parent else None

    def get_work_mode_name(self, obj):
        return obj.work_mode.name if obj.work_mode else None

    def get_location_name(self, obj):
        locs = obj.job_locations.select_related('location').all()
        if locs.exists():
            return locs[0].location.get_full_path()
        return 'Location Not Specified'

    def get_locations(self, obj):
        res = []
        for jl in obj.job_locations.select_related('location').all():
            res.append({
                'id': jl.location.id,
                'name': jl.location.name,
                'full_path': jl.location.get_full_path(),
                'state': jl.location.get_state(),
                'district': jl.location.get_district(),
            })
        return res

    def get_skills(self, obj):
        res = []
        for js in obj.job_skills.select_related('skill').all():
            res.append({
                'id': js.skill.id,
                'name': js.skill.name,
                'is_required': js.is_required,
            })
        return res

    def get_is_saved(self, obj):
        request = self.context.get('request')
        if request and request.user and request.user.is_authenticated and hasattr(request.user, 'candidate_profile'):
            return SavedJob.objects.filter(candidate=request.user.candidate_profile, job=obj).exists()
        return False

    def get_is_applied(self, obj):
        request = self.context.get('request')
        if request and request.user and request.user.is_authenticated and hasattr(request.user, 'candidate_profile'):
            return Application.objects.filter(candidate=request.user.candidate_profile, job=obj).exists()
        return False

    def get_is_expired(self, obj):
        if obj.status == Job.Status.EXPIRED:
            return True
        if obj.application_deadline and obj.application_deadline < timezone.now().date():
            return True
        return False


class ApplicationStatusHistorySerializer(serializers.ModelSerializer):
    changed_by_name = serializers.SerializerMethodField()

    class Meta:
        model = ApplicationStatusHistory
        fields = (
            'id',
            'status',
            'changed_by',
            'changed_by_name',
            'notes',
            'created_at',
        )

    def get_changed_by_name(self, obj):
        if not obj.changed_by:
            return 'System'
        u = obj.changed_by
        return f"{u.first_name} {u.last_name}".strip() or u.username


class ApplicationMessageSerializer(serializers.ModelSerializer):
    sender_name = serializers.SerializerMethodField()
    sender_role = serializers.SerializerMethodField()

    class Meta:
        model = ApplicationMessage
        fields = (
            'id',
            'application',
            'sender',
            'sender_name',
            'sender_role',
            'message',
            'is_read',
            'created_at',
        )

    def get_sender_name(self, obj):
        u = obj.sender
        return f"{u.first_name} {u.last_name}".strip() or u.username

    def get_sender_role(self, obj):
        return obj.sender.role if obj.sender else 'UNKNOWN'


class CandidateInterviewSerializer(serializers.ModelSerializer):
    job_title = serializers.SerializerMethodField()
    company_name = serializers.SerializerMethodField()
    scheduled_at_formatted = serializers.SerializerMethodField()

    class Meta:
        model = Interview
        fields = (
            'id',
            'application',
            'job',
            'job_title',
            'company_name',
            'interview_type',
            'scheduled_date',
            'scheduled_time',
            'scheduled_at_formatted',
            'location',
            'meeting_link',
            'phone_number',
            'round_title',
            'notes',
            'status',
            'result',
            # The candidate's own request, cleared when the employer moves or cancels the interview.
            'reschedule_request',
            'created_at',
            'updated_at',
        )

    def get_job_title(self, obj):
        return obj.job.title if obj.job else (obj.application.job.title if obj.application and obj.application.job else 'Position')

    def get_company_name(self, obj):
        job_obj = obj.job or (obj.application.job if obj.application else None)
        if job_obj and job_obj.hr:
            return job_obj.hr.company_name or 'Employer'
        return 'Employer'

    def get_scheduled_at_formatted(self, obj):
        if obj.scheduled_date and obj.scheduled_time:
            return f"{obj.scheduled_date} at {obj.scheduled_time.strftime('%I:%M %p')}"
        elif obj.scheduled_date:
            return str(obj.scheduled_date)
        return 'TBD'


class CandidateApplicationDetailSerializer(serializers.ModelSerializer):
    job = CandidateJobSerializer(read_only=True)
    resume = ResumeSerializer(read_only=True)
    status_history = ApplicationStatusHistorySerializer(many=True, read_only=True)
    messages = ApplicationMessageSerializer(many=True, read_only=True)
    interview = serializers.SerializerMethodField()

    class Meta:
        model = Application
        fields = (
            'id',
            'job',
            'candidate',
            'status',
            'application_type',
            'applied_at',
            'reviewed_at',
            'remarks',
            'resume',
            'status_history',
            'messages',
            'interview',
            'created_at',
            'updated_at',
        )

    def get_interview(self, obj):
        active_interview = obj.interviews.exclude(status=Interview.Status.CANCELLED).order_by('-created_at').first()
        if active_interview:
            return CandidateInterviewSerializer(active_interview).data
        return None


class CandidateApplicationSubmitSerializer(serializers.Serializer):
    job_id = serializers.IntegerField(required=True)
    resume_id = serializers.IntegerField(required=False, allow_null=True)
    application_type = serializers.CharField(required=False, default='PROFILE_RESUME')
    phone_number = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    candidate_note = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    current_ctc = serializers.CharField(required=False, allow_blank=True, max_length=30)
    notice_period = serializers.CharField(required=False, allow_blank=True, max_length=30)

    def validate(self, attrs):
        job_id = attrs.get('job_id')
        try:
            job = Job.objects.get(id=job_id)
        except Job.DoesNotExist:
            raise serializers.ValidationError({"job_id": "Job does not exist."})

        if job.status != Job.Status.PUBLISHED or (job.hr and not job.hr.user.is_active):
            raise serializers.ValidationError({"job_id": "This job is not active or accepting applications."})

        if job.application_deadline and job.application_deadline < timezone.now().date():
            if job.status != Job.Status.EXPIRED:
                job.status = Job.Status.EXPIRED
                job.save(update_fields=['status'])
            raise serializers.ValidationError({"job_id": f"This job listing has expired as of {job.application_deadline} and is no longer accepting applications."})

        request = self.context.get('request')
        candidate_profile = request.user.candidate_profile

        existing_app = Application.objects.filter(candidate=candidate_profile, job=job).first()
        # The job decides whether a resume is needed, not the request.
        raw_app_type = str(job.application_type or 'PROFILE_RESUME').upper()
        if 'SIMPLE' in raw_app_type or 'LOCAL' in raw_app_type:
            app_type = 'SIMPLE_LOCAL'
        else:
            app_type = 'PROFILE_RESUME'
        attrs['application_type'] = app_type
        resume_id = attrs.get('resume_id')

        # 1. Resolve resume object from resume_id if provided
        resume_obj = None
        if resume_id:
            try:
                resume_obj = Resume.objects.get(id=resume_id, candidate=candidate_profile)
            except Resume.DoesNotExist:
                raise serializers.ValidationError({"resume_id": "Selected resume does not exist or belong to your profile."})

        # 2. If not explicitly specified, fall back to candidate's default or primary resume
        if not resume_obj:
            resume_obj = candidate_profile.resumes.filter(is_default=True).first() or candidate_profile.resumes.first()

        # 3. For professional jobs, a resume is required
        if not resume_obj and app_type == 'PROFILE_RESUME':
            raise serializers.ValidationError({"resume_id": "A resume is required for professional applications. Please upload a resume first."})

        attrs['resume_obj'] = resume_obj
        attrs['job_obj'] = job

        # 4. Handle existing application: update resume if new resume_obj provided and return
        if existing_app:
            if resume_obj and existing_app.resume_id != resume_obj.id:
                existing_app.resume = resume_obj
                existing_app.save(update_fields=['resume'])
            attrs['existing_app'] = existing_app
            return attrs

        return attrs


class SavedJobSerializer(serializers.ModelSerializer):
    job = CandidateJobSerializer(read_only=True)

    class Meta:
        model = SavedJob
        fields = (
            'id',
            'candidate',
            'job',
            'created_at',
        )
