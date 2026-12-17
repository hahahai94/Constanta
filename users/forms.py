# users/forms.py
from django import forms
from django.contrib.auth.forms import UserCreationForm, PasswordChangeForm
from django.contrib.auth.validators import UnicodeUsernameValidator
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import UploadedFile
from django.core.validators import MinLengthValidator

from chat.utils.uploads import normalize_avatar
from users.models import (
    User, USERNAME_MIN_LENGTH, USERNAME_MAX_LENGTH,
)


class RegistrationForm(UserCreationForm):
    class Meta:
        model = User
        fields = ['username', 'nick', 'password1', 'password2']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['username'].label = 'Логин'
        self.fields['nick'].label = 'Никнейм'
        self.fields['nick'].required = False
        self.fields['password1'].label = 'Пароль'
        self.fields['password2'].label = 'Повторите пароль'

    def clean_nick(self):
        nick = (self.cleaned_data.get('nick') or '').strip()
        return nick or None


class ProfileForm(forms.ModelForm):
    avatar = forms.FileField(
        required=False,
        widget=forms.FileInput(attrs={'class': 'form-control'}),
    )

    class Meta:
        model = User
        fields = ['nick', 'email', 'avatar', 'bio']
        widgets = {
            'nick': forms.TextInput(attrs={'class': 'form-control'}),
            'email': forms.EmailInput(attrs={'class': 'form-control'}),
            'bio': forms.Textarea(attrs={'class': 'form-control', 'rows': 3}),
            'avatar': forms.FileInput(attrs={'class': 'form-control'}),
        }

    def clean_nick(self):
        nick = (self.cleaned_data.get('nick') or '').strip()
        return nick or None

    def clean_avatar(self):
        avatar = self.cleaned_data.get('avatar')
        if isinstance(avatar, UploadedFile):
            try:
                normalize_avatar(avatar)
            except ValidationError as exc:
                raise forms.ValidationError(exc.messages) from exc
        return avatar


class ChangeUsernameForm(forms.Form):
    # Валидатор тот же, что у модели User: без него смена логина принимала
    # произвольные символы (включая кавычки), что давало stored XSS через
    # inline-обработчики в шаблонах.
    username = forms.CharField(
        max_length=USERNAME_MAX_LENGTH,
        label="Новый логин",
        validators=[
            UnicodeUsernameValidator(),
            MinLengthValidator(USERNAME_MIN_LENGTH),
        ],
        help_text=(
            f'От {USERNAME_MIN_LENGTH} до {USERNAME_MAX_LENGTH} символов. '
            'Только буквы, цифры и @/./+/-/_.'
        ),
    )

    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop('user', None)
        super().__init__(*args, **kwargs)

    def clean_username(self):
        username = self.cleaned_data['username']
        if User.objects.filter(username=username).exclude(id=self.user.id).exists():
            raise forms.ValidationError("Этот логин уже занят")
        return username


class ChangePasswordForm(PasswordChangeForm):
    new_password1 = forms.CharField(
        label="Новый пароль",
        widget=forms.PasswordInput(attrs={'class': 'form-control'}),
    )
    new_password2 = forms.CharField(
        label="Подтверждение пароля",
        widget=forms.PasswordInput(attrs={'class': 'form-control'}),
    )
